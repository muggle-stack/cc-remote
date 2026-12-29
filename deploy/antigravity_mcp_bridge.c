/* One agy stdio connection to a Wrapper-owned MCP server. The Wrapper
 * handles all framing, authorization and tool execution. Keep in sync with
 * cc_remote/wrapper/antigravity_mcp_stdio.py, including mount teardown. */
#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#endif
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static int connection;
static int lifetime;

static _Noreturn void fail(void) {
    fputs("CC Remote session tool connection closed.\n", stderr);
    _exit(1);
}

static int private_entry(const struct stat *entry) {
    return entry->st_uid == geteuid() && !(entry->st_mode & 077);
}

static void open_mount(const char *endpoint) {
    struct sockaddr_un addr = {0};
    struct stat dir, sock, owner;
    char parent[sizeof(addr.sun_path)];
    const char *slash = strrchr(endpoint, '/');
    size_t len = strlen(endpoint);
    if (len >= sizeof(addr.sun_path) || endpoint[0] != '/' || !slash ||
        slash == endpoint || !slash[1])
        fail();
    size_t prefix = (size_t)(slash - endpoint);
    memcpy(parent, endpoint, prefix);
    parent[prefix] = '\0';
    if (lstat(parent, &dir) || !S_ISDIR(dir.st_mode) || !private_entry(&dir) ||
        lstat(endpoint, &sock) || !S_ISSOCK(sock.st_mode) || !private_entry(&sock))
        fail();

    /* Open nonblocking so even an invalid FIFO cannot hang startup. */
    char marker[sizeof(parent) + sizeof("/mount.lock")];
    memcpy(marker, parent, prefix);
    memcpy(marker + prefix, "/mount.lock", sizeof("/mount.lock"));
    lifetime = open(marker, O_RDONLY | O_NONBLOCK | O_NOFOLLOW);
    if (lifetime < 0 || fstat(lifetime, &owner) || !S_ISREG(owner.st_mode) ||
        !private_entry(&owner))
        fail();

    addr.sun_family = AF_UNIX;
#ifdef __APPLE__
    addr.sun_len = sizeof(addr);
#endif
    memcpy(addr.sun_path, endpoint, len + 1);
    connection = socket(AF_UNIX, SOCK_STREAM, 0);
    if (connection < 0 || connect(connection, (struct sockaddr *)&addr, sizeof(addr)))
        fail();
}

static int forward(int from, int to) {
    char data[65536];
    for (;;) {
        ssize_t n = read(from, data, sizeof(data));
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return n == 0;
        for (ssize_t sent = 0; sent < n;) {
            ssize_t m = write(to, data + sent, (size_t)(n - sent));
            if (m < 0 && errno == EINTR)
                continue;
            if (m <= 0)
                return 0;
            sent += m;
        }
    }
}

static void *from_stdin(void *unused) {
    (void)unused;
    forward(STDIN_FILENO, connection);
    shutdown(connection, SHUT_WR);
    return NULL;
}

static void *watch_mount(void *unused) {
    (void)unused;
    while (flock(lifetime, LOCK_SH) < 0 && errno == EINTR) {}
    /* Only teardown revokes the mount. No timeout for a slow consumer. */
    _exit(0);
}

int main(int argc, char **argv) {
    pthread_t watcher, input;
    if (argc != 2)
        fail();
    if (!strcmp(argv[1], "--probe")) {
        puts("cc-remote-mcp-bridge/1");
        return 0;
    }
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR)
        fail();
    open_mount(argv[1]);
    if (pthread_create(&watcher, NULL, watch_mount, NULL) ||
        pthread_create(&input, NULL, from_stdin, NULL))
        fail();
    /* Do not join the stdin reader. agy can keep its end open indefinitely. */
    _exit(forward(connection, STDOUT_FILENO) ? 0 : 1);
}
