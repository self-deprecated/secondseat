// Grants, window claims, audit chains and the agent input connection. Python and the native ingress
// share them, so there is one place that decides whether input may be sent. The ingress answers
// ordinary clicks, keys, ASCII text and scrolling here. It leaves everything else to Python, always
// before anything was sent or recorded.
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include "slot.h"

static double clock_ms(clockid_t id) {
    struct timespec t;
    clock_gettime(id, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec / 1e6;
}

// --- Keyed BLAKE2s-256 (RFC 7693) ---------------------------------------------------------------

static const uint32_t IV[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                               0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};

static uint32_t ror(uint32_t x, int n) { return x >> n | x << (32 - n); }

static void compress(uint32_t h[8], const uint8_t block[64], uint64_t t, int last) {
    static const uint8_t S[10][16] = {
        {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}, {14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3},
        {11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4}, {7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8},
        {9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13}, {2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9},
        {12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11}, {13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10},
        {6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5}, {10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0}};
    static const uint8_t P[8][4] = {{0, 4, 8, 12}, {1, 5, 9, 13}, {2, 6, 10, 14}, {3, 7, 11, 15},
                                    {0, 5, 10, 15}, {1, 6, 11, 12}, {2, 7, 8, 13}, {3, 4, 9, 14}};
    uint32_t m[16], v[16];
    memcpy(m, block, 64);  // little-endian, like the only machines this is built for
    memcpy(v, h, 32);
    memcpy(v + 8, IV, 32);
    v[12] ^= (uint32_t)t;
    v[13] ^= (uint32_t)(t >> 32);
    if (last) v[14] = ~v[14];
    for (int r = 0; r < 10; r++) {
        for (int i = 0; i < 8; i++) {
            uint32_t *a = v + P[i][0], *b = v + P[i][1], *c = v + P[i][2], *d = v + P[i][3];
            *a += *b + m[S[r][2 * i]], *d = ror(*d ^ *a, 16), *c += *d, *b = ror(*b ^ *c, 12);
            *a += *b + m[S[r][2 * i + 1]], *d = ror(*d ^ *a, 8), *c += *d, *b = ror(*b ^ *c, 7);
        }
    }
    for (int i = 0; i < 8; i++) h[i] ^= v[i] ^ v[i + 8];
}

static void blake2s(const uint8_t key[32], const char *data, size_t n, char hex[65]) {
    uint32_t h[8];
    uint8_t block[64] = {0};
    memcpy(h, IV, 32);
    h[0] ^= 0x01010000 ^ 32 << 8 ^ 32;
    memcpy(block, key, 32);
    uint64_t t = 64;
    compress(h, block, t, !n);
    while (n) {
        size_t k = n < 64 ? n : 64;
        memset(block, 0, 64);
        memcpy(block, data, k);
        data += k, n -= k, t += k;
        compress(h, block, t, !n);
    }
    const uint8_t *out = (const uint8_t *)h;
    static const char digits[] = "0123456789abcdef";
    for (int i = 0; i < 32; i++) {
        hex[2*i] = digits[out[i] >> 4];
        hex[2*i + 1] = digits[out[i] & 15];
    }
    hex[64] = 0;
}

// --- Grants and their audit chains --------------------------------------------------------------

#define EVENTS 4096  // retained per grant

struct event {
    char *fields;  // the JSON that was signed
    char hash[65];
};

struct grant {
    struct grant *next;
    char id[33];
    char *app_ids;       // JSON for the compositor
    double expires;      // CLOCK_REALTIME, ms
    atomic_int revoked;
    int act, observe;
    uint64_t owner;      // anonymous compositor tag, unrelated to the grant credential
    atomic_int marked;
    atomic_int seat_fd;  // unique input and coverage channel, closed after the grant drains
    pthread_mutex_t channel;  // one reader of this grant's input replies
    int extended;        // a task may use windows beyond app_ids at the moment
    int inflight;        // native actions, under `lock`
    pthread_mutex_t lock;
    pthread_cond_t idle;
    // The chain has its own lock, since tasks record as well.
    pthread_mutex_t chain;
    uint8_t key[32];
    char anchor[65], head[65];
    uint64_t sequence;
    size_t capacity;
    struct event *events;  // a ring: the event with sequence number s is at (s - 1) % EVENTS
};

static pthread_mutex_t grants_lock = PTHREAD_MUTEX_INITIALIZER;
static struct grant *grants;

struct grant *grant_new(const char *id, const char *app_ids, double expires, int act, int observe, uint64_t owner, const uint8_t *key) {
    struct grant *g = calloc(1, sizeof *g);
    if (!g || !(g->app_ids = strdup(app_ids)) || strlen(id) >= sizeof g->id) abort();
    strcpy(g->id, id);
    strcpy(g->anchor, id);
    strcpy(g->head, id);
    memcpy(g->key, key, 32);
    g->expires = expires;
    g->act = act;
    g->observe = observe;
    g->owner = owner;
    atomic_init(&g->seat_fd, -1);
    pthread_mutex_init(&g->lock, NULL);
    pthread_mutex_init(&g->chain, NULL);
    pthread_mutex_init(&g->channel, NULL);
    pthread_cond_init(&g->idle, NULL);
    pthread_mutex_lock(&grants_lock);
    g->next = grants;
    grants = g;
    pthread_mutex_unlock(&grants_lock);
    return g;
}

int grant_marked(struct grant *g) { return g->marked; }

static struct grant *enter(const char *id, int observing) {
    pthread_mutex_lock(&grants_lock);
    struct grant *g = grants;
    while (g && strcmp(g->id, id)) g = g->next;
    if (g) {
        pthread_mutex_lock(&g->lock);
        int usable = !g->revoked && (observing ? g->observe : g->act) && !g->extended && clock_ms(CLOCK_REALTIME) < g->expires;
        g->inflight += usable;
        pthread_mutex_unlock(&g->lock);
        if (!usable) g = NULL;
    }
    pthread_mutex_unlock(&grants_lock);
    return g;
}

static void leave(struct grant *g) {
    pthread_mutex_lock(&g->lock);
    if (!--g->inflight) pthread_cond_broadcast(&g->idle);
    pthread_mutex_unlock(&g->lock);
}

// Refuses further native actions. Returns whether none is under way.
int grant_stop(struct grant *g, int cancel_fd) {
    pthread_mutex_lock(&g->lock);
    g->revoked = 1;
    int idle = !g->inflight;
    pthread_mutex_unlock(&g->lock);
    // Nonblocking, level-triggered for every waiter. A full eventfd
    // is already readable. The caller owns its lifetime under grant.idle.
    if (cancel_fd >= 0)
        while (eventfd_write(cancel_fd, 1) && errno == EINTR) {}
    return idle;
}

// After grant_stop, waits for native actions to end, for up to 5 s. Returns whether they did.
int grant_drain(struct grant *g) {
    struct timespec until;
    clock_gettime(CLOCK_REALTIME, &until);
    until.tv_sec += 5;
    pthread_mutex_lock(&g->lock);
    int e = 0;
    while (g->inflight && !e) e = pthread_cond_timedwait(&g->idle, &g->lock, &until);
    int idle = !g->inflight;
    pthread_mutex_unlock(&g->lock);
    return idle;
}

void grant_extended(struct grant *g, int yes) {
    pthread_mutex_lock(&g->lock);
    g->extended = yes;
    pthread_mutex_unlock(&g->lock);
}

// Both Python and native operations have drained before this runs. A
// repeated revoke can close the same channel at most once.
void grant_retire(struct grant *g) {
    int fd = atomic_exchange(&g->seat_fd, -1);
    if (fd >= 0) close(fd);
}

void grant_free(struct grant *g) {
    pthread_mutex_lock(&grants_lock);
    struct grant **p = &grants;
    while (*p != g) p = &(*p)->next;
    *p = g->next;
    pthread_mutex_unlock(&grants_lock);
    if (!grant_stop(g, -1) && !grant_drain(g)) return;  // leaked rather than freed in use
    grant_retire(g);
    for (size_t i = 0; i < g->capacity; i++) free(g->events[i].fields);
    free(g->events);
    free(g->app_ids);
    pthread_mutex_destroy(&g->channel);
    free(g);
}

// `app` is JSON. Never pass anything of an action besides its window.
void audit_record(struct grant *g, const char *kind, int ok, int64_t window, const char *app) {
    char id[24] = "null", *fields, *data;
    if (window >= 0) snprintf(id, sizeof id, "%lld", (long long)window);
    pthread_mutex_lock(&g->chain);
    size_t at = g->sequence++ % EVENTS;
    if (at == g->capacity) {
        g->capacity = g->capacity ? g->capacity * 2 : 16;
        g->events = realloc(g->events, g->capacity * sizeof *g->events);
        if (!g->events) abort();
        memset(g->events + at, 0, (g->capacity - at) * sizeof *g->events);
    }
    struct event *e = g->events + at;
    if (e->fields) strcpy(g->anchor, e->hash);
    int n = asprintf(&fields, "{\"seq\": %llu, \"t_ms\": %.3f, \"kind\": \"%s\", \"ok\": %s, \"window_id\": %s, \"app_id\": %s}",
                     (unsigned long long)g->sequence, clock_ms(CLOCK_REALTIME), kind, ok ? "true" : "false", id, app);
    if (n < 0 || (n = asprintf(&data, "%s%s", g->head, fields)) < 0) abort();
    blake2s(g->key, data, (size_t)n, g->head);
    free(data);
    free(e->fields);
    e->fields = fields;
    strcpy(e->hash, g->head);
    pthread_mutex_unlock(&g->chain);
}

// The anchor, then the fields and hash of every event from the oldest, then the head, one per line.
// Free the result with audit_free.
char *audit_dump(struct grant *g) {
    char *text = NULL;
    size_t size = 0;
    FILE *f = open_memstream(&text, &size);
    if (!f) abort();
    pthread_mutex_lock(&g->chain);
    fprintf(f, "%s\n", g->anchor);
    for (uint64_t s = g->sequence > EVENTS ? g->sequence - EVENTS : 0; s < g->sequence; s++)
        fprintf(f, "%s\n%s\n", g->events[s % EVENTS].fields, g->events[s % EVENTS].hash);
    fprintf(f, "%s\n", g->head);
    pthread_mutex_unlock(&g->chain);
    if (fclose(f)) abort();
    return text;
}
void audit_free(char *text) { free(text); }

// --- Claims: one writer per window --------------------------------------------------------------

struct claim {
    int64_t window;
    const void *owner;
    int brief;  // one batch of input, which others of the same owner wait for
};

static struct {
    pthread_mutex_t lock;
    pthread_cond_t released;
    struct claim held[64];
    int count;
} claims = {.lock = PTHREAD_MUTEX_INITIALIZER, .released = PTHREAD_COND_INITIALIZER};

// Returns 0 if somebody else has the window. A brief claim waits its turn behind other brief ones
// of its owner, and never behind a task or another grant.
int claim_window(int64_t window, const void *owner, int brief) {
    pthread_mutex_lock(&claims.lock);
    int i, result = 0;
    for (;;) {
        for (i = 0; i < claims.count && claims.held[i].window != window; i++) {}
        if (i == claims.count) {
            if (claims.count < (int)(sizeof claims.held / sizeof *claims.held)) {
                claims.held[claims.count++] = (struct claim){window, owner, brief};
                result = 1;
            }
            break;
        }
        if (!brief || !claims.held[i].brief || claims.held[i].owner != owner) break;
        pthread_cond_wait(&claims.released, &claims.lock);
    }
    pthread_mutex_unlock(&claims.lock);
    return result;
}

void release_window(int64_t window) {
    pthread_mutex_lock(&claims.lock);
    for (int i = 0; i < claims.count; i++)
        if (claims.held[i].window == window) {
            claims.held[i] = claims.held[--claims.count];
            break;
        }
    pthread_cond_broadcast(&claims.released);
    pthread_mutex_unlock(&claims.lock);
}

// --- Compositor channels ----------------------------------------------------------------------

// Niri dispatches whole batches atomically. Let simple batches from
// distinct grants travel concurrently, but keep shortcuts and arbitrary
// Python batches exclusive through the compositor's async copy barrier.
// Each grant's connection is also its clipboard lease.
#ifdef PTHREAD_RWLOCK_WRITER_NONRECURSIVE_INITIALIZER_NP
static pthread_rwlock_t seat_gate = PTHREAD_RWLOCK_WRITER_NONRECURSIVE_INITIALIZER_NP;
#else
static pthread_rwlock_t seat_gate = PTHREAD_RWLOCK_INITIALIZER;
#endif
static pthread_mutex_t overlay_lock = PTHREAD_MUTEX_INITIALIZER;
static atomic_int overlay_fd = -1;
static struct sockaddr_un address;

// Held over a whole drag, so that no other pointer event ends up in its grab.
static pthread_mutex_t pointer;

void input_init(const char *path) {
    address.sun_family = AF_UNIX;
    strncpy(address.sun_path, path, sizeof address.sun_path - 1);
    pthread_mutexattr_t attr;
    pthread_mutexattr_init(&attr);
    pthread_mutexattr_settype(&attr, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&pointer, &attr);
}
void pointer_lock(void) { pthread_mutex_lock(&pointer); }
static int pointer_trylock(void) { return pthread_mutex_trylock(&pointer) == 0; }
void pointer_unlock(void) { pthread_mutex_unlock(&pointer); }

static int exchange(atomic_int *channel, const char *request, size_t n, char *reply, size_t cap) {
    int fd = *channel;
    if (fd < 0) {
        *channel = fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0 || connect(fd, (struct sockaddr *)&address, sizeof address)) return -1;
    }
    while (n) {
        ssize_t k = send(fd, request, n, MSG_NOSIGNAL);
        if (k < 0 && errno == EINTR) continue;
        if (k <= 0) return -1;
        request += k, n -= (size_t)k;
    }
    size_t used = 0;
    while (!used || reply[used - 1] != '\n') {
        ssize_t k = recv(fd, reply + used, cap - 1 - used, 0);
        if (k < 0 && errno == EINTR) continue;
        if (k <= 0) return -1;
        used += (size_t)k;
    }
    reply[used - 1] = 0;
    return 0;
}

static const char *send_batch(struct grant *g, const char *request, size_t n, char *error, size_t cap,
                              unsigned *overlaid, int cleanup, int simple, int *fallback) {
    const char *result = NULL;
    pthread_mutex_t *lock = overlaid ? &overlay_lock : &g->channel;
    atomic_int *channel = overlaid ? &overlay_fd : &g->seat_fd;
    char reply[4096];
    pthread_mutex_lock(lock);
    if (!overlaid) {
        if (simple) pthread_rwlock_rdlock(&seat_gate);
        else pthread_rwlock_wrlock(&seat_gate);
    }
    if (!cleanup && g && g->revoked) result = "\"revoked\"";
    else if (!cleanup && g && clock_ms(CLOCK_REALTIME) >= g->expires) result = "\"expired\"";
    else if (exchange(channel, request, n, reply, sizeof reply)) {
        int fd = atomic_exchange(channel, -1);
        if (fd >= 0) close(fd);
        result = "\"compositor_disconnected\"";
    } else if (!overlaid && !strcmp(reply, "{\"Ok\":\"AgentFallback\"}")) {
        if (fallback) *fallback = 1;
    } else if (overlaid ? sscanf(reply, "{\"Ok\":{\"AgentOverlaid\":%u}}", overlaid) != 1
                        : strcmp(reply, "{\"Ok\":\"Handled\"}")) {
        static const char err[] = "{\"Err\":";
        size_t k = strlen(reply);
        if (strncmp(reply, err, sizeof err - 1) || k - sizeof err >= cap) result = "\"internal\"";
        else {
            memcpy(error, reply + sizeof err - 1, k - sizeof err);
            error[k - sizeof err] = 0;
            result = error;
        }
    }
    if (!overlaid) pthread_rwlock_unlock(&seat_gate);
    pthread_mutex_unlock(lock);
    return result;
}

const char *input_send(struct grant *g, const char *request, size_t n, char *error, size_t cap,
                       int *fallback) {
    return send_batch(g, request, n, error, cap, NULL, 0, 0, fallback);
}

// Cleanup is the only permitted operation after revocation. It must use
// the grant's existing channel so the compositor recognizes the drag.
void input_leave(struct grant *g) {
    static const char leave[] = "{\"AgentInput\":{\"id\":null,\"human_idle_ms\":0,\"events\":[\"Leave\"]}}\n";
    char error[256];
    send_batch(g, leave, sizeof leave - 1, error, sizeof error, NULL, 1, 0, NULL);
}

const char *overlay_send(struct grant *g, const char *request, size_t n, char *error, size_t cap,
                         unsigned *count) {
    if (g) g->marked = 1;
    return send_batch(g, request, n, error, cap, count, 0, 0, NULL);
}

// --- Actions ------------------------------------------------------------------------------------

// keys.py owns these: evdev codes by character, +256 with Shift, and by lower-case name.
static uint16_t characters[128];
static struct key_name { char name[12]; uint16_t code, modifier; } names[96];
static int name_count;

void act_character(int c, int code, int shift) { characters[c] = (uint16_t)(code + (shift ? 256 : 0)); }
void act_name(const char *name, int code, int modifier) {
    if (name_count == sizeof names / sizeof *names || strlen(name) >= sizeof names->name) abort();
    struct key_name *k = names + name_count++;
    strcpy(k->name, name);
    k->code = (uint16_t)code;
    k->modifier = (uint16_t)modifier;
}

enum { SHIFT = 42 };

struct out {
    char *p, *end;  // p is NULL after an overflow
    int events;
};

__attribute__((format(printf, 2, 3))) static void put(struct out *o, const char *format, ...) {
    if (!o->p) return;
    va_list args;
    va_start(args, format);
    int n = vsnprintf(o->p, (size_t)(o->end - o->p), format, args);
    va_end(args);
    o->p = n < 0 || n >= o->end - o->p ? NULL : o->p + n;
}

static void event(struct out *o, const char *name, const char *a, const char *x, const char *b, const char *y) {
    put(o, "%s{\"%s\":{\"%s\":%s,\"%s\":%s}}", o->events++ ? "," : "", name, a, x, b, y);
}

static void key(struct out *o, int code, int pressed) {
    char text[12];
    snprintf(text, sizeof text, "%d", code);
    event(o, "Key", "code", text, "pressed", pressed ? "true" : "false");
}

static const struct key_name *find_name(const char *name, size_t n) {
    for (int i = 0; i < name_count; i++)
        if (strlen(names[i].name) == n && !strncasecmp(names[i].name, name, n)) return names + i;
    return NULL;
}

static int combo(struct out *o, const char *text) {
    int held[4], count = 0;
    const char *plus;
    if (strchr(text, ' ')) return 0;  // Python strips these
    while ((plus = strchr(text, '+'))) {
        const struct key_name *k = find_name(text, (size_t)(plus - text));
        if (!k || !k->modifier || count == 4) return 0;
        held[count++] = k->code;
        text = plus + 1;
    }
    const struct key_name *k = find_name(text, strlen(text));
    int code;
    if (k) code = k->code;
    else {
        if (!text[0] || text[1] || (uint8_t)text[0] > 127 || !(code = characters[(uint8_t)text[0]])) return 0;
        if (code >= 256 && !count) held[count++] = SHIFT;
        code &= 255;
    }
    // Give terminal clipboard bridges time to install the new offer.
    // The checked Python path stages focus before this chord.
    if (code == 47 && count == 2 && ((held[0] == 29 && held[1] == SHIFT) ||
                                     (held[1] == 29 && held[0] == SHIFT))) return 0;
    for (int i = 0; i < count; i++) key(o, held[i], 1);
    key(o, code, 1);
    key(o, code, 0);
    while (count) key(o, held[--count], 0);
    return 1;
}

static int type(struct out *o, const char *text) {
    int shifted = 0;
    for (; *text; text++) {
        int code = (uint8_t)*text < 128 ? characters[(uint8_t)*text] : 0;
        if (!code) return 0;
        if (code >> 8 != shifted) key(o, SHIFT, shifted = code >> 8);
        key(o, code & 255, 1);
        key(o, code & 255, 0);
    }
    if (shifted) key(o, SHIFT, 0);
    return 1;
}

// The members of a flat JSON object with plain strings and numbers, in place.
struct member { char *name, *value; int quoted; };

static char *skip(char *p) {
    while (*p == ' ') p++;
    return p;
}

static char *quoted(char *p, char **text) {
    if (*p != '"') return NULL;
    *text = ++p;
    while (*p != '"') {
        if ((uint8_t)*p < 32 || (uint8_t)*p > 126 || *p == '\\') return NULL;
        p++;
    }
    *p = 0;
    return p + 1;
}

static int parse(char *p, struct member *m, int cap) {
    int n = 0;
    if (*(p = skip(p)) != '{') return 0;
    do {
        if (n == cap) return 0;
        if (!(p = quoted(skip(p + 1), &m[n].name)) || *(p = skip(p)) != ':') return 0;
        p = skip(p + 1);
        if ((m[n].quoted = *p == '"')) {
            if (!(p = quoted(p, &m[n].value))) return 0;
        } else {
            m[n].value = p;
            while (*p == '-' || *p == '.' || (*p >= '0' && *p <= '9') || (*p >= 'a' && *p <= 'z')) p++;
            if (p == m[n].value) return 0;
        }
        char *end = p, next = *(p = skip(p));
        if (next != ',' && next != '}') return 0;
        *end = 0;
        for (int i = 0; i < n; i++)
            if (!strcmp(m[i].name, m[n].name)) return 0;
        n++;
        if (next == '}') return *skip(p + 1) ? 0 : n;
    } while (1);
}

// Decimal, without an exponent, and short enough to be finite and valid as a double.
static int number(const char *s, int whole) {
    s += *s == '-' && !whole;
    size_t a = strspn(s, "0123456789");
    if (!a || a > 9 || (a > 1 && *s == '0')) return 0;
    if (!s[a]) return 1;
    if (whole || s[a] != '.') return 0;
    size_t b = strspn(s + a + 1, "0123456789");
    return b && b < 20 && !s[a + 1 + b];
}

// Answers `act --grant ID --json ACTION` and returns 1, or returns 0 with nothing done.
int act_answer(const char *arg, const char *end, char *scratch, size_t cap, size_t *length) {
    double start = clock_ms(CLOCK_MONOTONIC);
    const char *id = NULL, *json = NULL;
    for (arg += strlen(arg) + 1; arg < end; arg += strlen(arg) + 1) {
        const char **value = !strcmp(arg, "--grant") ? &id : !strcmp(arg, "--json") ? &json : NULL;
        arg += strlen(arg) + 1;
        if (!value || *value || arg >= end) return 0;
        *value = arg;
    }
    char copy[2048];
    if (!id || !json || strlen(json) >= sizeof copy) return 0;
    strcpy(copy, json);
    struct member m[12];
    int n = parse(copy, m, 12);
    const char *kind = NULL, *window = NULL, *x = NULL, *y = NULL, *dx = "0", *dy = "0";
    const char *button = "left", *count = "1", *text = NULL, *chord = NULL;
    for (int i = 0; i < n; i++) {
        const struct { const char *name, **value; int form; } known[] = {
            {"type", &kind, 'q'}, {"window_id", &window, 'i'}, {"x", &x, 'n'}, {"y", &y, 'n'}, {"dx", &dx, 'n'},
            {"dy", &dy, 'n'}, {"button", &button, 'q'}, {"count", &count, 'i'}, {"text", &text, 'q'},
            {"combo", &chord, 'q'}, {"background", NULL, 'b'}};
        size_t k = 0;
        while (k < sizeof known / sizeof *known && strcmp(known[k].name, m[i].name)) k++;
        if (k == sizeof known / sizeof *known || (known[k].form == 'q') != m[i].quoted) return 0;
        const char *v = m[i].value;
        if (known[k].form == 'b' ? strcmp(v, "true") && strcmp(v, "false")
                                 : known[k].form != 'q' && !number(v, known[k].form == 'i')) return 0;
        if (known[k].value) *known[k].value = v;
    }
    if (!kind || !window) return 0;

    struct grant *g = enter(id, 0);
    if (!g) return 0;
    int64_t target = strtoll(window, NULL, 10);
    char app[512], error[256];
    int handled = 0, moves = 0;
    struct out o = {.p = scratch, .end = scratch + cap};
    put(&o, "{\"AgentInput\":{\"id\":%s,\"app_ids\":%s,\"owner\":%llu,\"expires_ms\":%llu,"
            "\"human_idle_ms\":0,\"events\":[", window, g->app_ids,
            (unsigned long long)g->owner, (unsigned long long)g->expires);
    if (!strcmp(kind, "click") && x && y) {
        const char *code = !strcmp(button, "left") ? "272" : !strcmp(button, "right") ? "273"
                         : !strcmp(button, "middle") ? "274" : NULL;
        int times = !strcmp(count, "1") ? 1 : !strcmp(count, "2") ? 2 : 0;
        event(&o, "Motion", "x", x, "y", y);
        for (int i = 0; i < times && code; i++) {
            event(&o, "Button", "button", code, "pressed", "true");
            event(&o, "Button", "button", code, "pressed", "false");
        }
        handled = moves = code && times;
    } else if (!strcmp(kind, "scroll") && x && y) {
        event(&o, "Motion", "x", x, "y", y);
        event(&o, "Axis", "dx", dx, "dy", dy);
        handled = moves = 1;
    } else if (!strcmp(kind, "type") && text) {
        handled = type(&o, text);
    } else if (!strcmp(kind, "key") && chord) {
        handled = combo(&o, chord);
    }
    put(&o, "]}}\n");
    // Python refuses a claimed window, and explains why.
    if (!handled || !o.p || !window_app(target, app, sizeof app) || !claim_window(target, g, 1)) {
        leave(g);
        return 0;
    }
    // Likewise during a drag, which can take long. Python has more workers to wait with.
    if (moves && !pointer_trylock()) {
        release_window(target);
        leave(g);
        return 0;
    }
    int fallback = 0;
    const char *failed = send_batch(g, scratch, (size_t)(o.p - scratch), error, sizeof error,
                                    NULL, 0, moves || !strcmp(kind, "type"), &fallback);
    if (moves) pointer_unlock();
    release_window(target);
    audit_record(g, "act", !failed, target, app);
    leave(g);
    if (failed) *length = (size_t)snprintf(scratch, cap, "{\"ok\": false, \"error\": %s}\n", failed);
    else *length = (size_t)snprintf(scratch, cap, "{\"ok\": true, \"dispatch_ms\": %.2f, \"error\": null, \"delivery\": \"%s\"}\n",
                                    clock_ms(CLOCK_MONOTONIC) - start, fallback ? "seat0-fallback" : "agent-seat");
    return 1;
}

// --- Static guidance ---------------------------------------------------------------------------
// The compositor validates coordinates, text, layer limits and scope. Only
// copy validated JSON numbers into a request. Unusual number syntax
// (e.g. exponent notation) takes the general parser before any I/O.
static int rectangle(const char *s) {
    if (strlen(s) > 256 || *s++ != '[') return 0;
    for (int i = 0; i < 4; i++) {
        char part[32];
        s += strspn(s, " \t");
        size_t n = strspn(s, "-.0123456789");
        if (!n || n >= sizeof part) return 0;
        memcpy(part, s, n);
        part[n] = 0;
        if (!number(part, 0)) return 0;
        s += n;
        s += strspn(s, " \t");
        if (*s++ != (i == 3 ? ']' : ',')) return 0;
    }
    return !*s;
}

// Escape once for both the compositor request and the public reply. Each
// input byte expands to at most six bytes, including embedded newlines.
static int escape_field(const char **field, char *out, size_t capacity) {
    const char *s = *field;
    if (!s) return 1;
    if (strlen(s) > (capacity - 1) / 6) return 0;
    *field = out;
    while (*s) {
        unsigned char c = (unsigned char)*s++;
        if (c < 32) {
            snprintf(out, 7, "\\u%04x", (unsigned)c);
            out += 6;
        } else {
            if (c == '"' || c == '\\') *out++ = '\\';
            *out++ = (char)c;
        }
    }
    *out = 0;
    return 1;
}

int overlay_answer(const char *arg, const char *end, char *scratch, size_t cap, size_t *length) {
    double start = clock_ms(CLOCK_MONOTONIC);
    const char *kind = arg + strlen(arg) + 1;
    if (kind >= end) return 0;
    int clear = !strcmp(kind, "clear"), box = !strcmp(kind, "highlight");
    int note = !strcmp(kind, "callout"), status = !strcmp(kind, "status");
    int spot = !strcmp(kind, "spotlight");
    const char *state = NULL;
    int pause = 0, resume = 0;
    if (!clear && !box && !note && !status && !spot) return 0;

    const char *window = NULL, *grant_id = NULL, *ttl = NULL, *tag = NULL;
    const char *bounds = NULL, *label = NULL, *color = NULL, *x = NULL, *y = NULL, *text = NULL;
    const struct { const char *name, **value; int allowed; } options[] = {
        {"--window-id", &window, 1}, {"--grant", &grant_id, 1}, {"--ttl-ms", &ttl, !clear},
        {"--id", &tag, box || note}, {"--bounds", &bounds, box || spot}, {"--label", &label, box},
        {"--note", &label, spot},
        {"--state", &state, status}, {"--color", &color, box || spot || status}, {"--x", &x, note}, {"--y", &y, note}, {"--text", &text, note || status}};
    for (arg = kind + strlen(kind) + 1; arg < end; arg += strlen(arg) + 1) {
        if (status && !strcmp(arg, "--resume")) {
            resume = 1;
            continue;
        }
        if (status && !strcmp(arg, "--pause-on-takeover")) {
            pause = 1;
            continue;
        }
        const char **v = NULL;
        for (size_t i = 0; i < sizeof options / sizeof *options; i++)
            if (options[i].allowed && !strcmp(arg, options[i].name)) v = options[i].value;
        arg += strlen(arg) + 1;
        if (!v || *v || arg >= end) return 0;
        *v = arg;
    }
    if (state && strcmp(state, "running") && strcmp(state, "waiting") && strcmp(state, "paused")) return 0;
    if ((!clear && !window) || (window && !number(window, 1)) || (ttl && !number(ttl, 1)) ||
        ((box || spot) && (!bounds || !rectangle(bounds))) || ((note || status) && !text) ||
        (note && (!x || !y || !number(x, 0) || !number(y, 0)))) return 0;
    char id_json[64 * 6 + 1], content[2048 * 6 + 1];
    if (!escape_field(&tag, id_json, sizeof id_json) ||
        !escape_field((box || spot) ? &label : &text, content, sizeof content)) return 0;
    unsigned ms = ttl ? (unsigned)atoi(ttl) : 4000;
    if (!ms || ms > 600000) return 0;
    unsigned rgb = 0;
    if (color) {
        color += *color == '#';
        size_t n = strlen(color);
        if ((n != 3 && n != 6) || strspn(color, "0123456789abcdefABCDEF") != n) return 0;
        rgb = (unsigned)strtoul(color, NULL, 16);
        if (n == 3) rgb = ((rgb & 0xf00) << 8 | (rgb & 0xf0) << 4 | (rgb & 15)) * 17;
    }

    char app[512] = "null", error[256];
    int64_t target = window ? strtoll(window, NULL, 10) : -1;
    if (grant_id && window && !window_app(target, app, sizeof app)) return 0;
    struct grant *g = grant_id ? enter(grant_id, 1) : NULL;
    if (grant_id && !g) return 0;
    struct out o = {.p = scratch, .end = scratch + cap};
    put(&o, "{\"AgentOverlay\":{\"id\":%s,", window ? window : "null");
    if (g) {
        double remaining = g->expires - clock_ms(CLOCK_REALTIME);
        if (remaining < 1) { leave(g); return 0; }
        if (remaining < ms) ms = (unsigned)remaining;
        put(&o, "\"owner\":%llu,\"app_ids\":%s,", (unsigned long long)g->owner, g->app_ids);
    }
    if (tag) put(&o, "\"tag\":\"%s\",", tag);
    put(&o, "\"ttl_ms\":%u,\"mark\":", ms);
    if (clear) put(&o, "null");
    else if (box || spot) {
        put(&o, "{\"%s\":{\"bounds\":%s", spot ? "Spotlight" : "Highlight", bounds);
        if (label) put(&o, ",\"%s\":\"%s\"", spot ? "note" : "label", label);
        if (color) put(&o, ",\"color\":[%u,%u,%u]", rgb >> 16, rgb >> 8 & 255, rgb & 255);
        put(&o, "}}");
    } else if (note) put(&o, "{\"Callout\":{\"at\":[%s,%s],\"text\":\"%s\"}}", x, y, text);
    else {
        put(&o, "{\"Status\":{\"text\":\"%s\"", text);
        if (state) put(&o, ",\"state\":\"%s\"", state);
        if (resume) put(&o, ",\"resume\":true");
        if (pause) put(&o, ",\"pause_on_takeover\":true");
        if (color) put(&o, ",\"color\":[%u,%u,%u]", rgb >> 16, rgb >> 8 & 255, rgb & 255);
        put(&o, "}}");
    }
    put(&o, "}}\n");
    if (!o.p) { if (g) leave(g); return 0; }

    unsigned count = 0;
    const char *failed = overlay_send(g, scratch, (size_t)(o.p - scratch), error, sizeof error, &count);
    if (g) {
        if (!failed && g->revoked) failed = "\"revoked\"";
        if (!failed && clock_ms(CLOCK_REALTIME) >= g->expires) failed = "\"expired\"";
        char event_name[32];
        snprintf(event_name, sizeof event_name, "overlay_%s", kind);
        audit_record(g, event_name, !failed, target, app);
        leave(g);
    }

    o.p = scratch;
    if (failed) put(&o, "{\"ok\": false,\"error\":%s}\n", failed);
    else if (clear) put(&o, "{\"ok\": true,\"cleared\":%u}\n", count);
    else {
        put(&o, "{\"ok\": true,\"window_id\":%s,\"elapsed_ms\":%.3f", window, clock_ms(CLOCK_MONOTONIC) - start);
        if (tag) put(&o, ",\"id\":\"%s\"", tag);
        if (box || spot) put(&o, ",\"bounds\":%s", bounds);
        if (note) put(&o, ",\"x\":%s,\"y\":%s", x, y);
        if (text) put(&o, ",\"text\":\"%s\"", text);
        if (state) put(&o, ",\"state\":\"%s\"", state);
        put(&o, "}\n");
    }
    *length = (size_t)(o.p - scratch);
    return 1;
}
