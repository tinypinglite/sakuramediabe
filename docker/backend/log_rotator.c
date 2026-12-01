/*
 * Lightweight stdin-to-rotating-file tee for container runtime logs.
 *
 * Usage: log-rotator <log_path> <max_bytes> <backup_count>
 *
 * Reads raw bytes from stdin, mirrors them to stdout (for `docker logs`), and
 * appends them to <log_path> with shift rotation (<log_path>.1 .. .N).
 * Ignores SIGTERM/SIGINT so graceful shutdown logs are flushed until stdin EOF.
 */

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

static int write_all(int fd, const unsigned char *buf, size_t len) {
    size_t written = 0;
    while (written < len) {
        ssize_t n = write(fd, buf + written, len - written);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        written += (size_t)n;
    }
    return 0;
}

static int open_log_file(const char *path, int truncate_file, size_t *out_size) {
    int flags = O_WRONLY | O_CREAT | O_APPEND;
    if (truncate_file) {
        flags |= O_TRUNC;
    }
    int fd = open(path, flags, 0644);
    if (fd < 0) {
        return -1;
    }
    struct stat st;
    if (fstat(fd, &st) == 0 && st.st_size > 0) {
        *out_size = (size_t)st.st_size;
    } else {
        *out_size = 0;
    }
    return fd;
}

static int rotate_log_file(
    int *fd_ptr,
    const char *log_path,
    int backup_count,
    size_t *current_size
) {
    if (*fd_ptr >= 0) {
        close(*fd_ptr);
        *fd_ptr = -1;
    }
    if (backup_count > 0) {
        char src[PATH_MAX];
        char dst[PATH_MAX];
        for (int i = backup_count - 1; i >= 1; --i) {
            int n1 = snprintf(src, sizeof(src), "%s.%d", log_path, i);
            int n2 = snprintf(dst, sizeof(dst), "%s.%d", log_path, i + 1);
            if (n1 > 0 && (size_t)n1 < sizeof(src) && n2 > 0 && (size_t)n2 < sizeof(dst)) {
                (void)rename(src, dst);
            }
        }
        int n = snprintf(dst, sizeof(dst), "%s.1", log_path);
        if (n > 0 && (size_t)n < sizeof(dst)) {
            if (rename(log_path, dst) != 0 && errno != ENOENT) {
                fprintf(
                    stderr,
                    "Failed to rotate log file %s -> %s: %s\n",
                    log_path,
                    dst,
                    strerror(errno)
                );
                /* 归档失败时不截断活跃日志，保持原文件句柄等待下次重试。 */
                *fd_ptr = open_log_file(log_path, 0, current_size);
                return -1;
            }
        }
    } else {
        (void)unlink(log_path);
    }
    *fd_ptr = open_log_file(log_path, 1, current_size);
    return *fd_ptr >= 0 ? 0 : -1;
}

int main(int argc, char **argv) {
    if (argc != 4) {
        fprintf(stderr, "Usage: %s <log_path> <max_bytes> <backup_count>\n", argv[0]);
        return 2;
    }

    const char *log_path = argv[1];
    if (strlen(log_path) == 0 || strlen(log_path) + 16 >= PATH_MAX) {
        fprintf(stderr, "Invalid log_path\n");
        return 2;
    }

    char *end = NULL;
    errno = 0;
    if (argv[2][0] < '0' || argv[2][0] > '9') {
        fprintf(stderr, "Invalid max_bytes: %s\n", argv[2]);
        return 2;
    }
    unsigned long long max_bytes_ull = strtoull(argv[2], &end, 10);
    if (errno != 0 || end == argv[2] || *end != '\0' || max_bytes_ull == 0) {
        fprintf(stderr, "Invalid max_bytes: %s\n", argv[2]);
        return 2;
    }
    size_t max_bytes = (size_t)max_bytes_ull;

    errno = 0;
    if (argv[3][0] < '0' || argv[3][0] > '9') {
        fprintf(stderr, "Invalid backup_count: %s\n", argv[3]);
        return 2;
    }
    long backup_long = strtol(argv[3], &end, 10);
    if (errno != 0 || end == argv[3] || *end != '\0' || backup_long < 0 || backup_long > 1000) {
        fprintf(stderr, "Invalid backup_count: %s\n", argv[3]);
        return 2;
    }
    int backup_count = (int)backup_long;

    signal(SIGTERM, SIG_IGN);
    signal(SIGINT, SIG_IGN);
    signal(SIGPIPE, SIG_IGN);

    size_t current_size = 0;
    int log_fd = open_log_file(log_path, 0, &current_size);
    if (log_fd < 0) {
        fprintf(stderr, "Failed to open log file %s: %s\n", log_path, strerror(errno));
    }

    unsigned char buf[8192];
    for (;;) {
        ssize_t n = read(STDIN_FILENO, buf, sizeof(buf));
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (n == 0) {
            break;
        }

        size_t chunk = (size_t)n;
        (void)write_all(STDOUT_FILENO, buf, chunk);

        if (log_fd < 0) {
            log_fd = open_log_file(log_path, 0, &current_size);
        }
        size_t offset = 0;
        while (offset < chunk && log_fd >= 0) {
            if (current_size >= max_bytes) {
                if (rotate_log_file(&log_fd, log_path, backup_count, &current_size) != 0) {
                    break;
                }
            }
            size_t to_write = chunk - offset;
            size_t space = max_bytes - current_size;
            if (to_write > space) {
                /* Prefer rotating on a newline boundary so log lines are not split mid-line. */
                const unsigned char *nl = memchr(buf + offset, '\n', to_write);
                if (nl != NULL) {
                    to_write = (size_t)(nl - (buf + offset)) + 1;
                } else if (current_size > 0) {
                    to_write = space;
                }
            }
            if (write_all(log_fd, buf + offset, to_write) == 0) {
                current_size += to_write;
                offset += to_write;
            } else {
                close(log_fd);
                log_fd = -1;
            }
        }
    }

    if (log_fd >= 0) {
        close(log_fd);
    }
    return 0;
}
