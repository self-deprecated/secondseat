// Blocking ingress for the Unix broker. Called through CDLL without the
// Python GIL: even if a worker is doing OCR we can accept and read the full
// request, and answer health probes without scheduling a Python callback.
#define _GNU_SOURCE
#include <errno.h>
#ifdef __GLIBC__
#include <malloc.h>
#endif
#include <poll.h>
#include <sys/epoll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdatomic.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include "slot.h"

static void reply_n(int fd, const char *s, size_t n) {
    while (n) {
        ssize_t sent = send(fd, s, n, MSG_NOSIGNAL);
        if (sent < 0 && errno == EINTR) continue;
        if (sent <= 0) { shutdown(fd, SHUT_RDWR); break; }
        s += sent;
        n -= sent;
    }
}

static void reply(int fd, const char *s) { reply_n(fd, s, strlen(s)); }

// The reply to `windows`, while it matches the window list.
static struct {
    pthread_mutex_t lock;
    uint64_t generation;
    char *json;
    size_t size;
    char *apps;  // a line for each window: its id, a space, and its app ID as JSON
    struct sockaddr_un compositor;
    // Dedicated, one-reply MCP subscriptions. The ordinary epoll pool
    // owns the fds and retires them on peer disconnect or shutdown.
    int subscribers[64];
    size_t count;
} windows = {.lock = PTHREAD_MUTEX_INITIALIZER};

// Replace that reply, or withdraw it with size 0.
void broker_windows(const char *json, size_t size, const char *apps, const char *compositor) {
    char *copy = size ? malloc(size) : NULL;
    if (copy) memcpy(copy, json, size);
    char *lines = strdup(apps);
    pthread_mutex_lock(&windows.lock);
    windows.generation++;
    while (windows.count) shutdown(windows.subscribers[--windows.count], SHUT_RDWR);
    free(windows.apps);
    windows.apps = lines;
    free(windows.json);
    windows.json = copy;
    windows.size = copy ? size : 0;
    windows.compositor.sun_family = AF_UNIX;
    strncpy(windows.compositor.sun_path, compositor, sizeof windows.compositor.sun_path - 1);
    pthread_mutex_unlock(&windows.lock);
}

// Copies the app ID of a window as JSON. Returns 0 if there is no such window.
int window_app(int64_t id, char *app, size_t cap) {
    pthread_mutex_lock(&windows.lock);
    const char *p = windows.apps;
    size_t n = 0;
    while (p && *p) {
        char *text;
        int found = strtoll(p, &text, 10) == id;
        n = strcspn(++text, "\n");
        if (found) {
            if (n >= cap) n = 0;
            memcpy(app, text, n);
            app[n] = 0;
            break;
        }
        p = text + n + 1;
        n = 0;
    }
    pthread_mutex_unlock(&windows.lock);
    return n > 0;
}

// Niri shuts down this socket synchronously on entry to the lock sequence.
// Unlike a cached event, poll cannot lag behind a lock, or a compositor exit.
// No compositor round trip on the hot path. Older compositors fall back to
// the ordinary, checked Python path.
static pthread_mutex_t session_lock = PTHREAD_MUTEX_INITIALIZER;
static int watch = -1;

static int unlocked(void) {
    struct pollfd p = {.fd = watch, .events = POLLIN};
    return watch >= 0 && poll(&p, 1, 0) == 0;
}

int broker_unlocked(void) {
    static const char ask[] = "\"AgentWatchUnlock\"\n";
    pthread_mutex_lock(&session_lock);
    if (!unlocked()) {
        if (watch >= 0) close(watch);
        watch = -1;
        pthread_mutex_lock(&windows.lock);
        struct sockaddr_un addr = windows.compositor;
        pthread_mutex_unlock(&windows.lock);
        int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd >= 0) {
            struct timeval timeout = {.tv_sec = 2};
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout);
            static const char ok[] = "{\"Ok\":\"Handled\"}\n";
            char answer[sizeof ok - 1];
            if (!connect(fd, (struct sockaddr *)&addr, sizeof addr) &&
                send(fd, ask, sizeof ask - 1, MSG_NOSIGNAL) == sizeof ask - 1 &&
                recv(fd, answer, sizeof answer, MSG_WAITALL) == sizeof answer &&
                !memcmp(answer, ok, sizeof answer))
                watch = fd;
            else close(fd);
        }
    }
    int ok = unlocked();
    pthread_mutex_unlock(&session_lock);
    return ok;
}

static int list_windows(int client, char *buf, size_t cap) {
    pthread_mutex_lock(&windows.lock);
    size_t size = windows.size <= cap ? windows.size : 0;
    memcpy(buf, windows.json ? windows.json : "", size);
    pthread_mutex_unlock(&windows.lock);
    if (!size || !broker_unlocked()) return 0;
    reply_n(client, buf, size);
    return 1;
}

// A subscriber also watches its own AgentWatchUnlock connection to
// this exact compositor. Both must remain quiet for reuse.
static void subscribe_windows(int fd, const char *path, char *buf, size_t cap) {
    size_t n = 0;
    pthread_mutex_lock(&windows.lock);
    if (!strcmp(path, windows.compositor.sun_path) && windows.size && windows.size <= cap &&
        windows.count < sizeof windows.subscribers / sizeof *windows.subscribers) {
        windows.subscribers[windows.count++] = fd;
        n = windows.size;
        memcpy(buf, windows.json, n);
    }
    pthread_mutex_unlock(&windows.lock);
    if (n && broker_unlocked()) reply_n(fd, buf, n);
    else shutdown(fd, SHUT_RDWR);
}

// Remove before any possible close or fd reuse.
static void unsubscribe(int fd) {
    pthread_mutex_lock(&windows.lock);
    for (size_t i = 0; i < windows.count; i++) {
        if (windows.subscribers[i] == fd) {
            windows.subscribers[i] = windows.subscribers[--windows.count];
            break;
        }
    }
    pthread_mutex_unlock(&windows.lock);
}

static struct slot *slots[16];
static int slot_count;

// glibc's opaque mutex is a different size on x86-64 and AArch64.
size_t slot_mutex_size(void) { return sizeof(pthread_mutex_t); }

// Called for every frame before the broker begins to serve.
int slot_init(struct slot *slot, size_t size) {
    if (size != sizeof *slot || slot_count == sizeof slots / sizeof *slots) return -1;
    atomic_init(&slot->target, -1);
    slots[slot_count++] = slot;
    return pthread_mutex_init(&slot->lock, NULL);
}
int slot_lock(struct slot *slot) { return pthread_mutex_lock(&slot->lock); }
int slot_trylock(struct slot *slot) { return pthread_mutex_trylock(&slot->lock); }
int slot_unlock(struct slot *slot) { return pthread_mutex_unlock(&slot->lock); }

// Under the slot mutex, like all changes of assignment. Native clients
// can look up a busy slot but must verify it again after taking the lock.
void slot_target(struct slot *slot, int64_t target) {
    atomic_store_explicit(&slot->target, target, memory_order_relaxed);
}

static double now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec / 1e6;
}

// A single burst of accessibility reads. No native AT-SPI parsing:
// the Python reader publishes a verified tree and two borrowed fds.
// The compositor hangs up synchronously on input, lock, commit or close.
// Toolkit signals invalidate even before an application repaints. All
// Python drains and closes withdraw the tree under this same mutex.
static struct {
    uint64_t generation;
    int64_t target;
    double start;
    struct pollfd guards[2];
    size_t size;
    char json[65000];
} tree;

uint64_t tree_withdraw(void) {
    pthread_mutex_lock(&windows.lock);
    explicit_bzero(tree.json, tree.size);
    tree.size = 0;
    uint64_t generation = windows.generation;
    pthread_mutex_unlock(&windows.lock);
    return generation;
}

void tree_publish(uint64_t generation, int64_t id, double start, int compositor, int toolkit,
                  const char *json, size_t size) {
    if (size > sizeof tree.json || compositor < 0 || toolkit < 0) return;
    pthread_mutex_lock(&windows.lock);
    tree.generation = generation;
    tree.target = id;
    tree.start = start;
    tree.guards[0] = (struct pollfd){.fd = compositor, .events = POLLIN};
    tree.guards[1] = (struct pollfd){.fd = toolkit, .events = POLLIN};
    memcpy(tree.json, json, size);
    tree.size = size;
    pthread_mutex_unlock(&windows.lock);
}

static int read_tree(int fd, const char *arg, const char *end, char *scratch) {
    static const char prefix[] = "a11y\0--window-id\0";
    if ((size_t)(end - arg) <= sizeof prefix || memcmp(arg, prefix, sizeof prefix - 1)) return 0;
    const char *id = arg + sizeof prefix - 1;
    size_t digits = strspn(id, "0123456789");
    if (!digits || digits > 18 || id + digits + 1 != end) return 0;
    int64_t target = strtoll(id, NULL, 10);
    pthread_mutex_lock(&windows.lock);
    double age = now_ms() - tree.start;
    size_t size = 0;
    if (tree.size && tree.target == target && tree.generation == windows.generation &&
        age >= 0 && age < 16 && poll(tree.guards, 2, 0) == 0) {
        size = tree.size;
        memcpy(scratch, tree.json, size);
    }
    pthread_mutex_unlock(&windows.lock);
    if (!size) return 0;
    int n = snprintf(scratch + size, 512, ", \"snapshot_age_ms\": %.3f}\n", age);
    reply_n(fd, scratch, size + n);
    return 1;
}

// Keep one bounded unscoped answer per frame. Empty needle means full OCR.
// The slot mutex covers the key, reply and pixels together.
struct text_reply {
    uint32_t version;
    size_t length;
    char data[];  // NUL-terminated needle, then serialized JSON
};

void slot_text(struct slot *s, uint32_t version, const char *needle, const char *json) {
    free(s->text);
    s->text = NULL;
    if (!json) return;
    size_t key = strlen(needle) + 1, n = strlen(json);
    if (key > 4096 || n > 65536) return;
    struct text_reply *t = malloc(sizeof *t + key + n);
    if (!t) return;
    t->version = version;
    t->length = n;
    memcpy(t->data, needle, key);
    memcpy(t->data + key, json, n);
    s->text = t;
}

// A pixel guard is available with a renewed 400 ms frame callback lease.
// Its clock starts before the request. Fail closed even on interrupted poll.
int slot_current(const struct slot *s) {
    if (s->guard < 0 || !s->live || s->fresh || s->version != s->guarded_version) return 0;
    struct pollfd guard = {.fd = s->guard, .events = POLLIN};
    double age = now_ms() - s->guarded_at;
    return age >= 0 && age < 350 && !poll(&guard, 1, 0);
}

// Capture also checks session lock and liveness. Discard history on any error.
static int refresh(struct slot *s, const char *id, const char *path) {
    char text[512], error[4096];
    int n = snprintf(text, sizeof text, "{\"AgentCapture\":{\"id\":%s,\"output\":null,\"path\":\"%s\","
             "\"next_frame\":false,\"reset\":false}}\n", id, s->path);
    s->fresh = 1;  // unless this succeeds
    int result = frame_capture(s->fd, text, (size_t)n, s->png, path, path != NULL, s->rgba, s->size, &s->damage,
                   error, sizeof error);
    if (result || s->damage) s->version++;
    if (result == -1) close(s->fd), s->fd = -1;
    s->fresh = result != 0;
    return result;
}

static int read_text(int fd, const char *arg, const char *end, char *scratch) {
    const char *id = NULL, *needle = !strcmp(arg, "ocr") ? "" : NULL;
    for (arg += strlen(arg) + 1; arg < end; arg += strlen(arg) + 1) {
        const char *flag = arg;
        arg += strlen(arg) + 1;
        if (arg >= end || !*arg) return 0;
        if (!id && !strcmp(flag, "--window-id")) id = arg;
        else if (!needle && !strcmp(flag, "--text")) needle = arg;
        else return 0;  // scoped, unusual or malformed requests always use Python
    }
    if (!id || !needle || *id == '0') return 0;
    size_t digits = strspn(id, "0123456789");
    if (!digits || digits > 18 || id[digits]) return 0;
    int64_t target = strtoll(id, NULL, 10);
    for (int i = 0; i < slot_count; i++) {
        struct slot *s = slots[i];
        if (atomic_load_explicit(&s->target, memory_order_relaxed) != target) continue;
        if (pthread_mutex_trylock(&s->lock)) continue;
        struct text_reply *t = s->text;
        if (s->target != target || !s->live || s->fresh || s->fd < 0 ||
            !t || t->version != s->version || strcmp(t->data, needle)) {
            pthread_mutex_unlock(&s->lock);
            continue;
        }
        // Even when a commit withdraws a watch, a live refresh can
        // validate the same pixels without re-running text recognition.
        uint32_t logical = s->size[4];
        if (!slot_current(s) && (refresh(s, id, NULL) || s->version != t->version || s->size[4] != logical)) {
            pthread_mutex_unlock(&s->lock);
            return 0;
        }
        size_t len = t->length;
        memcpy(scratch, t->data + strlen(needle) + 1, len);
        pthread_mutex_unlock(&s->lock);
        reply_n(fd, scratch, len);
        return 1;
    }
    return 0;
}

// Answers a plain capture of a target whose last frame is retained, and returns the slot's index.
// Returns -1 without having replied for everything else, including any error: the caller then
// handles the request from the start.
static int capture(int client, const char *cwd, const char *arg, const char *end) {
    double start = now_ms();
    const char *out = NULL;
    int64_t target = 0;
    for (arg += strlen(arg) + 1; arg < end; arg += strlen(arg) + 1) {
        if (!strcmp(arg, "--fresh")) continue;  // every capture is
        int window = !strcmp(arg, "--window-id");
        if (!window && strcmp(arg, "--out")) return -1;
        arg += strlen(arg) + 1;
        if (arg >= end) return -1;
        if (!window) {
            out = arg;
            continue;
        }
        size_t digits = strspn(arg, "0123456789");
        if (!digits || digits > 18 || arg[digits]) return -1;
        target = strtoll(arg, NULL, 10);
        if (!target) return -1;
    }
    char path[4096], text[4600];
    if (!out || !*out) return -1;
    int length = snprintf(path, sizeof path, *out == '/' ? "%.0s%s" : "%s/%s", cwd, out);
    if (length >= (int)sizeof path) return -1;
    for (const char *p = path; *p; p++)
        if (*p < 32 || *p > 126 || *p == '"' || *p == '\\') return -1;  // needs escaping

    for (int i = 0; i < slot_count; i++) {
        struct slot *s = slots[i];
        // A speculative encoder may be finishing this very frame.
        // Wait at most a few milliseconds before handing off to Python,
        // which can grow its pool if a client is holding the slot.
        if (atomic_load_explicit(&s->target, memory_order_relaxed) != target) continue;
        if (pthread_mutex_trylock(&s->lock)) {
            struct timespec until;
            clock_gettime(CLOCK_MONOTONIC, &until);
            until.tv_nsec += 3000000;
            if (until.tv_nsec >= 1000000000) until.tv_sec++, until.tv_nsec -= 1000000000;
            if (pthread_mutex_clocklock(&s->lock, CLOCK_MONOTONIC, &until)) continue;
        }
        if (s->target != target || !s->live || s->fresh) {
            pthread_mutex_unlock(&s->lock);
            continue;
        }
        char id[24] = "null";
        if (target) snprintf(id, sizeof id, "%lld", (long long)target);
        // The compositor installed the guard in the same callback that
        // rendered these pixels. Only reuse fully encoded window frames.
        int ready = target && !s->size[3] && slot_current(s);
        if (!ready && s->fd < 0) {
            pthread_mutex_unlock(&s->lock);
            continue;
        }
        int result = ready ? png_write(s->png, path, s->rgba, s->size[0], s->size[1], 0, 0)
                           : refresh(s, id, path);
        uint32_t w = s->size[0], h = s->size[1];
        pthread_mutex_unlock(&s->lock);
        if (result) return -1;
        int n = snprintf(text, sizeof text, "{\"ok\": true, \"path\": \"%s\", \"width\": %u, \"height\": %u, "
                     "\"capture_ms\": %.2f, \"window_id\": %s, \"output\": null}\n", path, w, h, now_ms() - start, id);
        reply_n(client, text, (size_t)n);
        return i;
    }
    return -1;
}

// Whoever holds this lock serves. It lives in memory shared by the brokers. The kernel hands it on
// as soon as its holder dies, before it frees that process's memory and files.
static pthread_mutex_t *serving;
static struct {
    pthread_mutex_t lock;
    pthread_cond_t begun;
    int yes;
} local = {.lock = PTHREAD_MUTEX_INITIALIZER, .begun = PTHREAD_COND_INITIALIZER};

// Called once, before the first fork.
int broker_init(void) {
#ifdef __GLIBC__
    // Keep multi-megabyte scratch images out of per-thread arenas. With
    // glibc's adaptive threshold, freeing the first image can otherwise
    // leave a full frame resident in each worker after the window closes.
    mallopt(M_MMAP_THRESHOLD, 128 * 1024);
    // Many temporary clients can be active together. Keep the arena
    // count independent of the largest burst of concurrent observers.
    mallopt(M_ARENA_MAX, 2);
    // Release scratch pages from compiling the Python entry point before
    // the supervisor forks. Otherwise both brokers inherit them as well.
    malloc_trim(0);
#endif
    pthread_mutexattr_t attr;
    serving = mmap(NULL, sizeof *serving, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    return serving == MAP_FAILED || pthread_mutexattr_init(&attr) ||
           pthread_mutexattr_setpshared(&attr, PTHREAD_PROCESS_SHARED) ||
           pthread_mutexattr_setrobust(&attr, PTHREAD_MUTEX_ROBUST) || pthread_mutex_init(serving, &attr);
}

// Waits until no other broker serves, then lets this one's threads start. The calling thread owns
// the lock from then on and must live as long as the process.
static int broker_begin(void) {
    int e = pthread_mutex_lock(serving);
    if (e == EOWNERDEAD) e = pthread_mutex_consistent(serving);
    if (e) return e;
    pthread_mutex_lock(&local.lock);
    local.yes = 1;
    pthread_cond_broadcast(&local.begun);
    pthread_mutex_unlock(&local.lock);
    return 0;
}

void broker_wait(void) {
    pthread_mutex_lock(&local.lock);
    while (!local.yes) pthread_cond_wait(&local.begun, &local.lock);
    pthread_mutex_unlock(&local.lock);
}

// Legacy and oversized CLI requests end at EOF. A persistent client prefixes each request with
// NUL (impossible as the first byte of a cwd) and a little-endian uint32
// length, and waits for its newline-terminated reply before sending again.
// Prefix 1 uses the same length for just one request on either listener.
// Return idle sessions to epoll, so no worker is reserved for a quiet client.
// The control socket has its own pool and never accepts persistent sessions.
static int data_listener, data_pool, control_pool;
static __thread enum { ONESHOT, RESUMED, NEW_SESSION } session;

static int arm(int pool, int fd, int op) {
    struct epoll_event event = {.events = EPOLLIN | EPOLLONESHOT, .data.fd = fd};
    return epoll_ctl(pool, op, fd, &event);
}

int broker_pool(int listener, int control) {
    data_listener = listener;
    data_pool = epoll_create1(EPOLL_CLOEXEC);
    control_pool = epoll_create1(EPOLL_CLOEXEC);
    return data_pool < 0 || control_pool < 0 ||
           arm(data_pool, listener, EPOLL_CTL_ADD) || arm(control_pool, control, EPOLL_CTL_ADD);
}

static int next_client(int listener, int temporary) {
    // Don't sleep in accept on either shared socket. The kernel can
    // complete a sleeping accept in a dying broker, consuming a connection
    // that would otherwise be available to its successor.
    int pool = listener == data_listener ? data_pool : control_pool;
    session = ONESHOT;
    struct epoll_event event;
    int ready = epoll_wait(pool, &event, 1, temporary ? 1000 : -1);
    if (!ready) return -2;
    if (ready < 0) return -1;
    if (event.data.fd != listener) {
        unsubscribe(event.data.fd);
        session = RESUMED;
        return event.data.fd;
    }
    int fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
    int err = errno;
    if (arm(pool, listener, EPOLL_CTL_MOD)) _exit(1);
    if (fd < 0) { errno = err; return -1; }
    struct timeval timeout = {.tv_sec = 2};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout);
    return fd;
}

// Called from this same worker after dispatch, including Python dispatch.
void broker_done(int fd) {
    if (session == ONESHOT) close(fd);
    else if (arm(data_pool, fd, session == NEW_SESSION ? EPOLL_CTL_ADD : EPOLL_CTL_MOD)) {
        unsubscribe(fd);
        close(fd);
    }
}

static size_t read_request(int listener, int fd, char *buf, size_t cap) {
    ssize_t n;
    do n = recv(fd, buf, cap, 0); while (n < 0 && errno == EINTR);
    if (n <= 0) return 0;
    size_t used = (size_t)n;
    int framed = buf[0] == 0 || buf[0] == 1;
    if (framed) {
        int persistent = !buf[0];
        if (persistent ? listener != data_listener : session != ONESHOT) return 0;
        if (used < 5) {
            size_t need = 5 - used;
            if (recv(fd, buf + used, need, MSG_WAITALL) != (ssize_t)need) return 0;
            used = 5;
        }
        uint32_t len;
        memcpy(&len, buf + 1, 4);
        len = le32toh(len);
        if (len > cap || used - 5 > len) return 0;
        if (persistent && session == ONESHOT) session = NEW_SESSION;
        used -= 5;
        memmove(buf, buf + 5, used);
        cap = len;
    } else if (session == RESUMED) return 0;

    while (used < cap) {
        n = recv(fd, buf + used, cap - used, MSG_WAITALL);
        if (n < 0 && errno == EINTR) continue;
        if (n == 0 && !framed) break;
        if (n <= 0) return 0;
        used += (size_t)n;
    }
    if (!framed && used == cap) return 0;
    return used && !buf[used - 1] ? used : 0;
}

// Returns the length of one complete cwd + argv message. On success the
// caller owns *client and must call broker_done after sending the reply.
// Returns 0 after answering a request itself, so that the caller can prepare for what usually
// follows. Then *client is the index of the captured slot, or -1 for `windows`.
ssize_t broker_next(int listener, char *buf, size_t cap, int *client, const char *health, int leader, int temporary) {
    static __thread char scratch[65536];
    static __thread int started;
    if (!started) {
        // The takeover thread already has a buffer and a control listener.
        // Go straight from lock ownership to serving, without the GIL.
        if (leader) {
            if (broker_begin()) _exit(1);
        } else broker_wait();
        started = 1;
    }
    for (;;) {
        int fd = next_client(listener, temporary);
        if (fd == -2) return -2;
        if (fd < 0 && (errno == EINTR || errno == ECONNABORTED || errno == EAGAIN)) continue;
        if (fd < 0) return -1;
        size_t used = read_request(listener, fd, buf, cap);
        const char *args = used ? (const char *)memchr(buf, 0, used) + 1 : NULL;
        if (!args || args >= buf + used) {
            reply(fd, "{\"ok\": false, \"error\": \"invalid_request\"}\n");
            close(fd);
            continue;
        }
        if ((size_t)(buf + used - args) == sizeof("health") && !memcmp(args, "health", sizeof("health"))) {
            reply(fd, health);
            broker_done(fd);
            continue;
        }
        if (listener == data_listener) {
            static const char subscribe[] = "subscribe-windows";
            if (session == NEW_SESSION && (size_t)(buf + used - args) > sizeof subscribe &&
                !memcmp(args, subscribe, sizeof subscribe)) {
                subscribe_windows(fd, args + sizeof subscribe, scratch, sizeof scratch);
                broker_done(fd);
                continue;
            }
            if ((size_t)(buf + used - args) == sizeof("windows") &&
                !memcmp(args, "windows", sizeof("windows")) && list_windows(fd, scratch, sizeof scratch)) {
                broker_done(fd);
                *client = -1;
                return 0;
            }
            if (read_tree(fd, args, buf + used, scratch)) {
                broker_done(fd);
                continue;
            }
            if ((!strcmp(args, "ocr") || !strcmp(args, "find-text")) &&
                read_text(fd, args, buf + used, scratch)) {
                broker_done(fd);
                continue;
            }
            size_t length;
            if ((!strcmp(args, "act") && act_answer(args, buf + used, scratch, sizeof scratch, &length)) ||
                (!strcmp(args, "overlay") && overlay_answer(args, buf + used, scratch, sizeof scratch, &length))) {
                reply_n(fd, scratch, length);
                broker_done(fd);
                continue;
            }
            if (!strcmp(args, "capture") && (*client = capture(fd, buf, args, buf + used)) >= 0) {
                broker_done(fd);
                return 0;
            }
        }
        *client = fd;
        return (ssize_t)used;
    }
}

// Non-blocking watch fan-out. The caller pins the subscriber set and its
// guard under one lock. Revoke uses the same lock, so no outstanding
// dispatch can follow a terminal event. A slow reader loses only its own
// stream. Return a mask of the descriptors that must be retired.
uint32_t watch_send(int guard, const int *fds, unsigned count, const char *line, size_t length) {
    uint32_t failed = 0;
    for (unsigned i = 0; i < count && i < 32; i++) {
        struct pollfd p = {.fd = guard, .events = POLLIN};
        if (guard >= 0 && poll(&p, 1, 0) != 0) break;
        if (send(fds[i], line, length, MSG_NOSIGNAL | MSG_DONTWAIT) != (ssize_t)length)
            failed |= UINT32_C(1) << i;
    }
    return failed;
}
