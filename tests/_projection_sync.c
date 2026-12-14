/* Darwin-only test libraries. The witness is a separate image so dyld must
 * actually redirect its imports for the positive controls to be recorded. */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern int data_sync(int) __asm__("_fdatasync");
extern int sync_nocancel(int) __asm__("_fsync$NOCANCEL");
extern int control_nocancel(int, int, ...) __asm__("_fcntl$NOCANCEL");

#ifdef WITNESS
__attribute__((constructor)) static void witness(void) {
    /* Keep the trace in this helper. Its sysctl child may use a different ABI. */
    if (unsetenv("DYLD_INSERT_LIBRARIES") != 0) _exit(90);
    int fd = open(getenv("SYNC_WITNESS"), O_CREAT | O_WRONLY, 0600);
    if (fd < 0 || fsync(fd) < 0) _exit(91);
    data_sync(fd);
    sync_nocancel(fd);
    fcntl(fd, F_FULLFSYNC);
    control_nocancel(fd, F_FULLFSYNC);
    close(fd);
}
#else
static void record(int fd, const char *operation) {
    int saved = errno;
    char path[PATH_MAX];
    if (fcntl(fd, F_GETPATH, path) < 0) _exit(92);
    int log = open(getenv("SYNC_LOG"), O_CREAT | O_WRONLY | O_APPEND, 0600);
    if (log < 0 || dprintf(log, "%d %s %s\n", getpid(), operation, path) < 0) _exit(93);
    close(log);
    errno = saved;
}

static int trace_sync(int fd) {
    record(fd, "fsync");
    return fsync(fd);
}

static int trace_data(int fd) {
    record(fd, "fdatasync");
    return data_sync(fd);
}

static int trace_nocancel(int fd) {
    record(fd, "fsync_nocancel");
    return sync_nocancel(fd);
}

typedef int (*control_fn)(int, int, ...);
static int forward(control_fn call, int fd, int cmd, va_list args) {
    switch (cmd) {
    case F_BARRIERFSYNC:
        record(fd, "barrier");
        return call(fd, cmd);
    case F_FULLFSYNC:
        record(fd, call == fcntl ? "fullsync" : "fullsync_nocancel");
        return call(fd, cmd);
    case F_GETFD:
    case F_GETFL:
    case F_GETOWN:
        return call(fd, cmd);
    case F_DUPFD:
    case F_DUPFD_CLOEXEC:
    case F_SETFD:
    case F_SETFL:
    case F_SETOWN:
    case F_NOCACHE:
        return call(fd, cmd, va_arg(args, int));
    default:
        return call(fd, cmd, va_arg(args, void *));
    }
}

static int trace_control(int fd, int cmd, ...) {
    va_list args;
    va_start(args, cmd);
    int result = forward(fcntl, fd, cmd, args);
    va_end(args);
    return result;
}

static int trace_control_nocancel(int fd, int cmd, ...) {
    va_list args;
    va_start(args, cmd);
    int result = forward(control_nocancel, fd, cmd, args);
    va_end(args);
    return result;
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { const void *replacement, *original; } hooks[] = {
    {trace_sync, fsync},
    {trace_data, data_sync},
    {trace_nocancel, sync_nocancel},
    {trace_control, fcntl},
    {trace_control_nocancel, control_nocancel},
};
#endif
