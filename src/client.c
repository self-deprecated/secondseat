// Forward cwd and argv over the broker socket. Keep Linux process start
// cheap: this client needs just a handful of syscalls, no stdio or heap.
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <sys/uio.h>
#include <unistd.h>
#include "runtime.h"

#ifdef TINY_CLIENT
// Linux x86-64 initial stack and syscall ABIs. The kernel enters with
// argc on the 16-byte aligned stack followed by the argv pointers.
__asm__(".global _start\n"
        "_start:\n"
        "  mov (%rsp), %rdi\n"
        "  lea 8(%rsp), %rsi\n"
        "  call main\n"
        "  mov %eax, %edi\n"
        "  mov $60, %eax\n"
        "  syscall\n");

static inline long call(long nr, long a, long b, long c) {
    long result;
    __asm__ volatile ("syscall" : "=a"(result) : "a"(nr), "D"(a), "S"(b), "d"(c)
                      : "rcx", "r11", "memory");
    return result;
}
#else
#define call syscall
#endif

static int output(const char *p, size_t n) {
    while (n) {
        long k = call(SYS_write, STDOUT_FILENO, (long)p, n);
        if (k <= 0) return 1;
        p += k;
        n -= k;
    }
    return 0;
}

#define FAIL(reason) do { \
    static const char error[] = "{\"ok\": false, \"error\": \"" reason "\"}\n"; \
    output(error, sizeof error - 1); return 1; \
} while (0)

static int send_all(int fd, struct iovec *v, int n) {
    while (n) {
        struct msghdr msg = {.msg_iov = v, .msg_iovlen = n};
        long k = call(SYS_sendmsg, fd, (long)&msg, MSG_NOSIGNAL);
        if (k <= 0) return -1;
        while (n && (size_t)k >= v->iov_len) {
            k -= v->iov_len;
            v++;
            n--;
        }
        if (n) {
            v->iov_base = (char *)v->iov_base + k;
            v->iov_len -= k;
        }
    }
    return 0;
}

static int equal(const char *s, const char *t) {
    while (*s && *s == *t) s++, t++;
    return *s == *t;
}

// Sends the working directory and arguments, each with its NUL.
static int request(long fd, char *cwd, long length, int argc, char **argv) {
    struct iovec vec[64];
    vec[0] = (struct iovec){cwd, length};
    int used = 1;
    for (int i = 1; i < argc; i++) {
        char *end = argv[i];
        while (*end) end++;
        vec[used++] = (struct iovec){argv[i], end - argv[i] + 1};
        if (used == 64) {
            if (send_all(fd, vec, used)) return -1;
            used = 0;
        }
    }
    return send_all(fd, vec, used);
}

#include "help.h"

int main(int argc, char **argv) {
    if ((argc == 2 || argc == 3 || (argc == 4 && (equal(argv[1], "grant") || equal(argv[1], "overlay"))))
        && help_flag(argv[argc - 1])) return help(argc, argv);
    if ((argc == 2 && (equal(argv[1], "mcp-stdio") || equal(argv[1], "doctor"))) ||
        (argc == 3 && equal(argv[1], "mcp-stdio") && equal(argv[2], "--allow-grants"))) {
        const char *args[] = {equal(argv[1], "doctor") ? PREFIX "/bin/secondseat-doctor"
                                                      : PREFIX "/bin/secondseat-mcp", argv[2], NULL};
        call(SYS_execve, (long)args[0], (long)args, (long)(argv + argc + 1));
        FAIL("helper_unavailable");
    }
    int stream = (argc > 1 && equal(argv[1], "watch")) ||
                 (argc >= 3 && equal(argv[1], "status") &&
                  (equal(argv[2], "--watch") || (argc == 4 && equal(argv[3], "--watch"))));
    int priority = argc > 1 && (equal(argv[1], "grant") || equal(argv[1], "health"));
#ifdef USER_RUNTIME
    struct sockaddr_un runtime = {.sun_family = AF_UNIX};
    int resolved = broker_address(&runtime, priority);
    if (!resolved) FAIL("invalid_runtime_dir");
    if (resolved < 0) FAIL("daemon_unavailable");
    const struct sockaddr_un *addr = &runtime;
#else
    static const struct sockaddr_un normal = {
        .sun_family = AF_UNIX, .sun_path = PREFIX "/run/broker.sock"
    };
    static const struct sockaddr_un control = {
        .sun_family = AF_UNIX, .sun_path = PREFIX "/run/control.sock"
    };
    const struct sockaddr_un *addr = priority ? &control : &normal;
#endif
    // A broker that is killed can take an accepted connection with it. Its successor is ready at
    // once, so ask again, but only for what can be repeated: never an action, grant or task.
    int attempts = argc > 1 && (equal(argv[1], "health") || equal(argv[1], "windows") ||
                                equal(argv[1], "capture") || equal(argv[1], "a11y") ||
                                equal(argv[1], "ocr") || equal(argv[1], "find-text")) ? 2 : 1;
    char buf[16384];
    while (attempts--) {
        // Prepare the common, short command before waking the server.
        // On Linux argv strings need not be adjacent, so copy explicitly.
        // A length-prefixed one-shot can be dispatched on the first read.
        // Oversized argument vectors retain the original EOF framing.
        long cwd = call(SYS_getcwd, (long)(buf + 5), sizeof buf - 5, 0);
        if (cwd <= 0) FAIL("invalid_cwd");
        size_t used = 5 + (size_t)cwd;
        for (int i = 1; i < argc && used < sizeof buf; i++) {
            const char *p = argv[i];
            while (used < sizeof buf && (buf[used++] = *p++)) {}
        }
        long fd = call(SYS_socket, AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0 || call(SYS_connect, fd, (long)addr, sizeof *addr)) FAIL("daemon_unavailable");
        buf[0] = 1;
        for (int i = 0; i < 4; i++) buf[i + 1] = (char)((used - 5) >> (8 * i));
        struct iovec packet = {buf, used};
        if (used < sizeof buf ? send_all(fd, &packet, 1) : request(fd, buf + 5, cwd, argc, argv)) {
            call(SYS_close, fd, 0, 0);
            continue;
        }
        if (used == sizeof buf) call(SYS_shutdown, fd, SHUT_WR, 0);

        // Every reply starts with its "ok" field, even when split across reads.
        static const char fail[] = "{\"ok\": false";
        size_t total = 0;
        int failed = 1;
        long n;
        while ((n = call(SYS_read, fd, (long)buf, sizeof buf)) > 0) {
            for (long i = 0; i < n && total + i < sizeof fail - 1; i++)
                if (buf[i] != fail[total + i]) failed = 0;
            // Only watch and status --watch stream replies. Close before
            // writing the final chunk, even when stdout is a slow pipe.
            if (!stream && buf[n - 1] == '\n') {
                call(SYS_close, fd, 0, 0);
                return output(buf, n) || failed;
            }
            if (output(buf, n)) return 1;
            total += n;
        }
        if (total) return !stream || failed || n < 0;
        call(SYS_close, fd, 0, 0);
    }
    FAIL("daemon_disconnected");
}
