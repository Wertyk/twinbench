#include "hostsim.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define TB_LINK_FRAME_TIMEOUT_NS UINT64_C(2000000000)

enum { EXIT_USAGE = 64, EXIT_CONNECT = 69, EXIT_IO = 74, EXIT_PROTOCOL = 76 };
static volatile sig_atomic_t caught_signal;
static volatile sig_atomic_t signal_write_fd = -1;

typedef struct {
    tb_hostsim_queues_t queues;
    tb_core_storage_t storage;
    tb_core_t *core;
    int socket_fd, wake[2];
    bool hello, clock_failed, output_failed, stdin_closed, line_long, quit, i2c_abandoned;
    uint8_t rx[TB_LINK_MAX_FRAME], tx[TB_LINK_MAX_FRAME];
    size_t rx_count, rx_needed, tx_size, tx_sent;
    uint64_t rx_deadline;
    char line[TB_HOSTSIM_LINE_CAPACITY], output[65536];
    size_t line_size, output_start, output_size;
    uint64_t line_number;
    struct { uint32_t seq; bool occupied; } i2c_clients[TB_I2C_MAX_PENDING];
} runtime_t;

typedef struct {
    struct sockaddr_storage address;
    socklen_t address_size;
    uint64_t timeout_ns;
    struct { uint8_t trigger, echo; } sensors[TB_HCSR04_MAX_SENSORS];
    size_t sensor_count;
    bool reconnect;
} options_t;

static void on_signal(int number) {
    int saved = errno;
    caught_signal = number;
    if (signal_write_fd >= 0) {
        uint8_t byte = 1;
        ssize_t result = write((int)signal_write_fd, &byte, 1);
        (void)result;
    }
    errno = saved;
}

static uint64_t now_ns(runtime_t *runtime) {
    struct timespec stamp;
    if (clock_gettime(CLOCK_MONOTONIC, &stamp) != 0) {
        runtime->clock_failed = true;
        return 0;
    }
    return (uint64_t)stamp.tv_sec * UINT64_C(1000000000) + (uint64_t)stamp.tv_nsec;
}
static uint64_t port_now(void *context) { return now_ns(context); }
static tb_status_t port_send(void *context, const tb_link_frame_t *frame) {
    runtime_t *runtime = context;
    return tb_hostsim_send(&runtime->queues, frame);
}
static tb_status_t port_event(void *context, const tb_event_t *event) {
    runtime_t *runtime = context;
    return tb_hostsim_event(&runtime->queues, event);
}
static bool nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 &&
           fcntl(fd, F_SETFD, FD_CLOEXEC) == 0;
}
static bool restore_stdio(const int flags[2]) {
    bool restored = true;
    for (int fd = STDIN_FILENO; fd <= STDOUT_FILENO; ++fd) {
        if (flags[fd] >= 0 && fcntl(fd, F_SETFL, flags[fd]) != 0) {
            fprintf(stderr, "hostsim: STDIO_RESTORE_ERROR fd=%d errno=%d verdict=INCONCLUSIVE\n", fd, errno);
            restored = false;
        }
    }
    return restored;
}

static void output(runtime_t *runtime, const char *format, ...) {
    if (runtime->output_failed) return;
    if (runtime->output_start != 0u) {
        memmove(runtime->output, runtime->output + runtime->output_start, runtime->output_size);
        runtime->output_start = 0;
    }
    size_t space = sizeof(runtime->output) - runtime->output_size;
    va_list args;
    va_start(args, format);
    int length = vsnprintf(runtime->output + runtime->output_size, space, format, args);
    va_end(args);
    if (length < 0 || (size_t)length >= space) runtime->output_failed = true;
    else runtime->output_size += (size_t)length;
}
static void collect_events(runtime_t *runtime) {
    while (runtime->queues.event_count != 0u) {
        const tb_event_t *event = &runtime->queues.events[runtime->queues.event_head];
        output(runtime, "EVENT %" PRIu32 " %" PRIu64 " %u %u %u %" PRIu64 "\n",
               event->owner, event->token, (unsigned)event->pin, (unsigned)event->edge,
               (unsigned)event->level, event->t_ns);
        runtime->queues.event_head = (runtime->queues.event_head + 1u) % TB_HOSTSIM_QUEUE_CAPACITY;
        --runtime->queues.event_count;
    }
}
static void collect_i2c(runtime_t *runtime, bool abandoned) {
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        if (!runtime->i2c_clients[i].occupied) continue;
        tb_i2c_response_t response;
        uint32_t seq = runtime->i2c_clients[i].seq;
        tb_status_t status = tb_i2c_take(runtime->core, seq, &response);
        if (status == TB_EAGAIN && !abandoned) continue;
        if (status != TB_OK) {
            fprintf(stderr, "hostsim: I2C_TAKE_ERROR code=%u seq=%" PRIu32 " verdict=INCONCLUSIVE\n",
                    (unsigned)status, seq);
            runtime->output_failed = true;
            return;
        }
        if (abandoned) {
            output(runtime, "I2C_ABANDONED %" PRIu32 " verdict=INCONCLUSIVE\n", seq);
            runtime->i2c_abandoned = true;
        } else {
            char hex[TB_I2C_MAX_DATA * 2u + 1u];
            for (size_t j = 0; j < response.read_len; ++j)
                (void)snprintf(hex + 2u * j, 3, "%02x", (unsigned)response.data[j]);
            hex[response.read_len * 2u] = '\0';
            output(runtime, "I2C_RESULT %" PRIu32 " %u %u %s\n", seq, (unsigned)response.status,
                   (unsigned)response.read_len, response.read_len == 0u ? "-" : hex);
        }
        runtime->i2c_clients[i].occupied = false;
    }
}
static void flush_output(runtime_t *runtime) {
    if (runtime->output_size == 0u) return;
    ssize_t sent = write(STDOUT_FILENO, runtime->output + runtime->output_start, runtime->output_size);
    if (sent > 0) {
        runtime->output_start += (size_t)sent;
        runtime->output_size -= (size_t)sent;
    } else if (sent < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)
        runtime->output_failed = true;
}
static void command_line(runtime_t *runtime) {
    collect_i2c(runtime, false);
    ++runtime->line_number;
    uint64_t value = 0;
    tb_status_t status = TB_EINVAL;
    runtime->line[runtime->line_size] = '\0';
    if (!runtime->line_long)
        status = tb_hostsim_command(runtime->core, runtime->line, now_ns(runtime), &value, &runtime->quit);
    collect_events(runtime);
    output(runtime, "RESULT %" PRIu64 " %u %" PRIu64 "\n", runtime->line_number, (unsigned)status, value);
    const char *name = runtime->line + strspn(runtime->line, " \t\r");
    if (status == TB_OK && strcmp(name, "I2C_CANCEL") == 0) {
        for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i)
            if (runtime->i2c_clients[i].occupied && runtime->i2c_clients[i].seq == (uint32_t)value)
                runtime->i2c_clients[i].occupied = false;
    } else if (status == TB_OK && strncmp(name, "I2C_", 4) == 0) {
        size_t i = 0;
        while (i < TB_I2C_MAX_PENDING && runtime->i2c_clients[i].occupied) ++i;
        if (i == TB_I2C_MAX_PENDING) runtime->output_failed = true;
        else {
            runtime->i2c_clients[i].seq = (uint32_t)value;
            runtime->i2c_clients[i].occupied = true;
        }
    }
    runtime->line_size = 0;
    runtime->line_long = false;
}
static void end_commands(runtime_t *runtime) {
    runtime->stdin_closed = true;
    if (runtime->line_size != 0u || runtime->line_long) command_line(runtime);
}
static bool read_commands(runtime_t *runtime) {
    char buffer[1024];
    ssize_t length = read(STDIN_FILENO, buffer, sizeof(buffer));
    if (length == 0) {
        end_commands(runtime);
    } else if (length > 0) {
        for (size_t i = 0; i < (size_t)length && !runtime->quit; ++i) {
            if (buffer[i] == '\n') command_line(runtime);
            else if (buffer[i] == '\0') runtime->line_long = true;
            else if (runtime->line_size + 1u < sizeof(runtime->line))
                runtime->line[runtime->line_size++] = buffer[i];
            else runtime->line_long = true;
        }
    } else if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return false;
    return true;
}

static int receive_frame(runtime_t *runtime, const tb_link_frame_t *frame) {
    if (runtime->queues.tx_overflow) return EXIT_IO;
    tb_status_t status = tb_link_receive(runtime->core, frame);
    if (status != TB_OK)
        fprintf(stderr, "hostsim: RECEIVE_STATUS code=%u type=%u seq=%" PRIu32 "\n",
                (unsigned)status, (unsigned)frame->type, frame->seq);
    if (status == TB_EPROTO) return EXIT_PROTOCOL;
    if (frame->type == TB_LINK_HELLO && status == TB_OK) {
        runtime->hello = true;
        fprintf(stderr, "hostsim: SESSION_READY\n");
    }
    return runtime->queues.tx_overflow ? EXIT_IO : 0;
}
static int apply_due(runtime_t *runtime, uint64_t now) {
    if (runtime->queues.tx_overflow) return EXIT_IO;
    tb_link_frame_t frame;
    while (tb_hostsim_due(&runtime->queues, now, &frame)) {
        int result = receive_frame(runtime, &frame);
        if (result != 0) return result;
    }
    return 0;
}
static bool frame_expired(const runtime_t *runtime, uint64_t now) {
    if (runtime->rx_count == 0u || now < runtime->rx_deadline) return false;
    fprintf(stderr, "hostsim: TB_LINK_FRAME_TIMEOUT received=%zu needed=%zu INCONCLUSIVE\n",
            runtime->rx_count, runtime->rx_needed);
    return true;
}
static int read_link(runtime_t *runtime) {
    /* Bound each turn so a busy peer cannot starve commands, timers or signals. */
    for (size_t budget = 0; budget < 64u; ++budget) {
        if (frame_expired(runtime, now_ns(runtime))) return EXIT_IO;
        ssize_t received = read(runtime->socket_fd, runtime->rx + runtime->rx_count,
                                runtime->rx_needed - runtime->rx_count);
        if (received == 0) return EXIT_IO;
        if (received < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return 0;
            return EXIT_IO;
        }
        uint64_t received_at = now_ns(runtime);
        if (runtime->rx_count == 0u) runtime->rx_deadline = received_at + TB_LINK_FRAME_TIMEOUT_NS;
        else if (frame_expired(runtime, received_at)) return EXIT_IO;
        runtime->rx_count += (size_t)received;
        if (runtime->rx_count != runtime->rx_needed) continue;
        tb_link_frame_t frame;
        tb_link_error_t error = tb_link_decode(runtime->rx, runtime->rx_count, &frame);
        if (error == TB_LINK_SHORT && runtime->rx_count == TB_LINK_HEADER_SIZE) {
            /* Framing only; validation and payload decoding stay in the codec. */
            size_t payload = (size_t)runtime->rx[16] | ((size_t)runtime->rx[17] << 8u);
            runtime->rx_needed = TB_LINK_HEADER_SIZE + payload;
            continue;
        }
        if (error != TB_LINK_OK) {
            if (error == TB_LINK_VERSION_ERROR)
                fprintf(stderr, "hostsim: INCOMPATIBLE_VERSION received=%u supported=%u\n",
                        (unsigned)runtime->rx[2], TB_LINK_VERSION);
            else fprintf(stderr, "hostsim: INVALID_FRAME codec=%u\n", (unsigned)error);
            return EXIT_PROTOCOL;
        }
        runtime->rx_count = 0;
        runtime->rx_deadline = 0;
        runtime->rx_needed = TB_LINK_HEADER_SIZE;
        uint64_t now = now_ns(runtime);
        int result = apply_due(runtime, now);
        if (result != 0) return result;
        if (runtime->hello && frame.type == TB_LINK_GPIO_IN && frame.t_ns > now) {
            if (!tb_hostsim_defer(&runtime->queues, &frame)) return EXIT_IO;
        } else {
            result = receive_frame(runtime, &frame);
            if (result != 0) return result;
        }
        if (runtime->queues.tx_overflow) return 0;
    }
    return 0;
}
static int write_link(runtime_t *runtime) {
    if (runtime->queues.tx_overflow) return EXIT_IO;
    for (size_t budget = 0; budget < 64u; ++budget) {
        if (runtime->queues.tx_count == 0u) return 0;
        if (runtime->tx_size == 0u &&
            tb_link_encode(&runtime->queues.tx[runtime->queues.tx_head], runtime->tx,
                           sizeof(runtime->tx), &runtime->tx_size) != TB_LINK_OK) return EXIT_IO;
        ssize_t sent = write(runtime->socket_fd, runtime->tx + runtime->tx_sent,
                             runtime->tx_size - runtime->tx_sent);
        if (sent < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return 0;
            return EXIT_IO;
        }
        if (sent == 0) return EXIT_IO;
        runtime->tx_sent += (size_t)sent;
        if (runtime->tx_sent == runtime->tx_size) {
            runtime->queues.tx_head = (runtime->queues.tx_head + 1u) % TB_HOSTSIM_QUEUE_CAPACITY;
            --runtime->queues.tx_count;
            runtime->tx_size = 0;
            runtime->tx_sent = 0;
        }
    }
    return 0;
}
static int timeout_ms(uint64_t now, uint64_t deadline) {
    if (deadline <= now) return 0;
    uint64_t milliseconds = (deadline - now + UINT64_C(999999)) / UINT64_C(1000000);
    return milliseconds > (uint64_t)INT_MAX ? INT_MAX : (int)milliseconds;
}
static void disconnect_link(runtime_t *runtime) {
    if (runtime->socket_fd >= 0) close(runtime->socket_fd);
    if (runtime->queues.tx_overflow)
        fprintf(stderr, "hostsim: TB_LINK_TX_OVERFLOW dropped=%" PRIu32 " first_seq=%" PRIu32 " INCONCLUSIVE\n",
                tb_link_dropped(runtime->core), runtime->queues.tx_failed_seq);
    runtime->socket_fd = -1;
    runtime->rx_count = 0;
    runtime->rx_deadline = 0;
    runtime->rx_needed = TB_LINK_HEADER_SIZE;
    runtime->tx_size = 0;
    runtime->tx_sent = 0;
    runtime->hello = false;
    collect_i2c(runtime, false);
    tb_hostsim_disconnect(&runtime->queues, runtime->core);
    collect_events(runtime);
    collect_i2c(runtime, true);
}
static void log_connect_retries(size_t *attempts) {
    if (*attempts > 1u) fprintf(stderr, "hostsim: CONNECT_RETRY attempts=%zu\n", *attempts);
    *attempts = 0;
}
static int run(runtime_t *runtime, const options_t *options) {
    bool connecting = false;
    size_t attempts = 0;
    uint64_t deadline = now_ns(runtime) + options->timeout_ns;
    uint64_t retry_at = 0;
    while (caught_signal == 0 && !runtime->quit) {
        uint64_t now = now_ns(runtime);
        if (runtime->clock_failed || runtime->output_failed || runtime->queues.event_overflow)
            return EXIT_IO;
        if (!runtime->hello && now >= deadline) {
            log_connect_retries(&attempts);
            fprintf(stderr, "hostsim: CONNECT_TIMEOUT (TCP/HELLO deadline)\n");
            return EXIT_CONNECT;
        }
        if (runtime->socket_fd < 0 && now >= retry_at) {
            runtime->socket_fd = socket(options->address.ss_family, SOCK_STREAM, 0);
            if (runtime->socket_fd < 0 || !nonblocking(runtime->socket_fd)) return EXIT_IO;
            ++attempts;
            int result = connect(runtime->socket_fd, (const struct sockaddr *)&options->address,
                                 options->address_size);
            if (result == 0 || errno == EINPROGRESS) {
                connecting = result != 0;
                runtime->queues.available = !connecting;
            } else {
                disconnect_link(runtime);
                retry_at = now + UINT64_C(100000000);
            }
        }
        int due_result = apply_due(runtime, now_ns(runtime));
        if (due_result != 0 && !runtime->queues.tx_overflow) return due_result;
        if (!runtime->queues.tx_overflow) {
            tb_i2c_expire(runtime->core);
            tb_hcsr04_expire(runtime->core);
        }
        collect_i2c(runtime, false);
        collect_events(runtime);
        uint64_t wake_at = runtime->hello ? UINT64_MAX - UINT64_C(1000000) : deadline;
        if (runtime->socket_fd < 0 && retry_at < wake_at) wake_at = retry_at;
        if (runtime->queues.deferred_count != 0u && runtime->queues.deferred[0].t_ns < wake_at)
            wake_at = runtime->queues.deferred[0].t_ns;
        if (runtime->rx_count != 0u && runtime->rx_deadline < wake_at) wake_at = runtime->rx_deadline;
        uint64_t i2c_deadline = 0;
        if (tb_i2c_next_deadline(runtime->core, &i2c_deadline) == TB_OK && i2c_deadline < wake_at)
            wake_at = i2c_deadline;
        uint64_t sensor_deadline = 0;
        if (tb_hcsr04_next_deadline(runtime->core, &sensor_deadline) == TB_OK && sensor_deadline < wake_at)
            wake_at = sensor_deadline;
        short socket_events = connecting ? POLLOUT : 0;
        if (!connecting) socket_events |= POLLIN;
        if (runtime->queues.tx_count != 0u) socket_events |= POLLOUT;
        struct pollfd fds[] = {
            {runtime->wake[0], POLLIN, 0}, {runtime->socket_fd, socket_events, 0},
            {runtime->stdin_closed ? -1 : STDIN_FILENO, POLLIN, 0},
            {STDOUT_FILENO, runtime->output_size != 0u ? POLLOUT : 0, 0}
        };
        int ready = poll(fds, 4, runtime->queues.tx_overflow ? 0 : timeout_ms(now_ns(runtime), wake_at));
        if (ready < 0) {
            if (errno == EINTR) continue;
            return EXIT_IO;
        }
        if (caught_signal != 0) break;
        int link_result = runtime->queues.tx_overflow || frame_expired(runtime, now_ns(runtime)) ? EXIT_IO : 0;
        bool transport_connected = runtime->socket_fd >= 0 && !connecting;
        if (connecting && fds[1].revents != 0) {
            int error = 0;
            socklen_t size = sizeof(error);
            if (getsockopt(runtime->socket_fd, SOL_SOCKET, SO_ERROR, &error, &size) != 0 || error != 0)
                link_result = EXIT_IO;
            else {
                connecting = false;
                runtime->queues.available = true;
            }
        } else if (!connecting && link_result == 0) {
            if ((fds[1].revents & (POLLIN | POLLHUP)) != 0) link_result = read_link(runtime);
            if (link_result == 0 && (fds[1].revents & POLLOUT) != 0)
                link_result = write_link(runtime);
            if (link_result == 0 && (fds[1].revents & (POLLERR | POLLNVAL | POLLHUP)) != 0)
                link_result = EXIT_IO;
        }
        if (link_result != 0) {
            bool established = runtime->hello;
            disconnect_link(runtime);
            connecting = false;
            if (established) {
                fprintf(stderr, "hostsim: LINK_DISCONNECTED code=%d verdict=INCONCLUSIVE\n", link_result);
                attempts = 0;
            }
            if ((transport_connected && !options->reconnect) || link_result == EXIT_PROTOCOL) {
                log_connect_retries(&attempts);
                return link_result;
            }
            if (established) deadline = now_ns(runtime) + options->timeout_ns;
            retry_at = now_ns(runtime) + UINT64_C(100000000);
        }
        if (runtime->hello) log_connect_retries(&attempts);
        if ((fds[2].revents & POLLNVAL) != 0) end_commands(runtime);
        else {
            if ((fds[2].revents & (POLLIN | POLLHUP)) != 0 && !read_commands(runtime)) return EXIT_IO;
            if ((fds[2].revents & POLLERR) != 0) return EXIT_IO;
        }
        if ((fds[3].revents & (POLLERR | POLLHUP | POLLNVAL)) != 0)
            runtime->output_failed = true;
        else if ((fds[3].revents & POLLOUT) != 0) flush_output(runtime);
    }
    log_connect_retries(&attempts);
    if (runtime->queues.tx_overflow) return EXIT_IO;
    return caught_signal != 0 ? 128 + (int)caught_signal : 0;
}
static bool number(const char *text, unsigned long maximum, unsigned long *value) {
    if (text[0] < '0' || text[0] > '9') return false;
    errno = 0;
    char *end = NULL;
    *value = strtoul(text, &end, 10);
    return errno == 0 && *end == '\0' && *value != 0u && *value <= maximum;
}
static bool parse_options(int argc, char **argv, options_t *options) {
    const char *host = NULL;
    unsigned long port = 0, milliseconds = 3000;
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--reconnect") == 0) options->reconnect = true;
        else if (i + 1 < argc && strcmp(argv[i], "--host") == 0) host = argv[++i];
        else if (i + 1 < argc && strcmp(argv[i], "--port") == 0) {
            if (!number(argv[++i], 65535, &port)) return false;
        } else if (i + 1 < argc && strcmp(argv[i], "--timeout-ms") == 0) {
            if (!number(argv[++i], 600000, &milliseconds)) return false;
        } else if (i + 1 < argc && strcmp(argv[i], "--hcsr04") == 0) {
            if (options->sensor_count == TB_HCSR04_MAX_SENSORS) return false;
            const char *binding = argv[++i];
            char *end = NULL;
            if (binding[0] < '0' || binding[0] > '9') return false;
            errno = 0;
            unsigned long trigger = strtoul(binding, &end, 10);
            if (errno != 0 || *end != ':' || trigger >= TB_GPIO_COUNT) return false;
            binding = end + 1;
            if (binding[0] < '0' || binding[0] > '9') return false;
            errno = 0;
            unsigned long echo = strtoul(binding, &end, 10);
            if (errno != 0 || *end != '\0' || echo >= TB_GPIO_COUNT || trigger == echo) return false;
            for (size_t j = 0; j < options->sensor_count; ++j) {
                if (options->sensors[j].trigger == trigger || options->sensors[j].echo == echo ||
                    options->sensors[j].trigger == echo || options->sensors[j].echo == trigger) return false;
            }
            options->sensors[options->sensor_count].trigger = (uint8_t)trigger;
            options->sensors[options->sensor_count++].echo = (uint8_t)echo;
        } else return false;
    }
    if (host == NULL || port == 0u) return false;
    struct sockaddr_in *v4 = (struct sockaddr_in *)&options->address;
    struct sockaddr_in6 *v6 = (struct sockaddr_in6 *)&options->address;
    if (inet_pton(AF_INET, host, &v4->sin_addr) == 1) {
        v4->sin_family = AF_INET;
        v4->sin_port = htons((uint16_t)port);
        options->address_size = sizeof(*v4);
    } else if (inet_pton(AF_INET6, host, &v6->sin6_addr) == 1) {
        v6->sin6_family = AF_INET6;
        v6->sin6_port = htons((uint16_t)port);
        options->address_size = sizeof(*v6);
    } else return false;
    options->timeout_ns = (uint64_t)milliseconds * UINT64_C(1000000);
    return true;
}
int main(int argc, char **argv) {
    options_t options = {0};
    if (!parse_options(argc, argv, &options)) {
        fprintf(stderr, "Usage: twinbench-hostsim --host <numeric IPv4/IPv6> --port <1..65535> "
                        "[--reconnect] [--timeout-ms <1..600000>] [--hcsr04 <trigger>:<echo>]...\n");
        return EXIT_USAGE;
    }
    runtime_t runtime = {.socket_fd = -1, .wake = {-1, -1}, .rx_needed = TB_LINK_HEADER_SIZE};
    const int stdio_flags[] = {fcntl(STDIN_FILENO, F_GETFL), fcntl(STDOUT_FILENO, F_GETFL)};
    if (pipe(runtime.wake) != 0 || !nonblocking(runtime.wake[0]) || !nonblocking(runtime.wake[1]) ||
        stdio_flags[0] < 0 || stdio_flags[1] < 0 ||
        fcntl(STDIN_FILENO, F_SETFL, stdio_flags[0] | O_NONBLOCK) != 0 ||
        fcntl(STDOUT_FILENO, F_SETFL, stdio_flags[1] | O_NONBLOCK) != 0) {
        fprintf(stderr, "hostsim: SETUP_ERROR errno=%d\n", errno);
        (void)restore_stdio(stdio_flags);
        if (runtime.wake[0] >= 0) close(runtime.wake[0]);
        if (runtime.wake[1] >= 0) close(runtime.wake[1]);
        return EXIT_IO;
    }
    struct sigaction action = {0};
    action.sa_handler = on_signal;
    sigemptyset(&action.sa_mask);
    signal_write_fd = runtime.wake[1];
    bool signals_ok = sigaction(SIGINT, &action, NULL) == 0 && sigaction(SIGTERM, &action, NULL) == 0;
    action.sa_handler = SIG_IGN;
    signals_ok = signals_ok && sigaction(SIGPIPE, &action, NULL) == 0;
    tb_ports_t ports = {&runtime, port_now, port_event, port_send};
    int result = EXIT_IO;
    if (signals_ok && tb_core_init(&runtime.storage, &ports, &runtime.core) == TB_OK) {
        for (size_t i = 0; i < options.sensor_count; ++i) {
            if (tb_hcsr04_configure(runtime.core, options.sensors[i].trigger,
                                     options.sensors[i].echo) != TB_OK) {
                fprintf(stderr, "hostsim: SENSOR_SETUP_ERROR verdict=INCONCLUSIVE\n");
                runtime.output_failed = true;
            }
        }
        fprintf(stderr, "hostsim: STARTED\n");
        result = run(&runtime, &options);
        disconnect_link(&runtime);
        uint64_t deadline = now_ns(&runtime) + UINT64_C(1000000000);
        while (runtime.output_size != 0u && !runtime.output_failed && !runtime.clock_failed) {
            struct pollfd fd = {STDOUT_FILENO, POLLOUT, 0};
            int ready = poll(&fd, 1, timeout_ms(now_ns(&runtime), deadline));
            if (ready <= 0) {
                if (ready < 0 && errno == EINTR && now_ns(&runtime) < deadline) continue;
                runtime.output_failed = true;
            } else flush_output(&runtime);
        }
        if (runtime.output_failed || runtime.clock_failed || runtime.queues.event_overflow) {
            fprintf(stderr, "hostsim: LOCAL_IO_ERROR verdict=INCONCLUSIVE\n");
            result = EXIT_IO;
        }
    } else fprintf(stderr, "hostsim: SETUP_ERROR errno=%d\n", errno);
    signal_write_fd = -1;
    close(runtime.wake[0]);
    close(runtime.wake[1]);
    if (!restore_stdio(stdio_flags)) result = EXIT_IO;
    if (runtime.core != NULL) {
        uint32_t dropped = tb_link_dropped(runtime.core);
        fprintf(stderr, "hostsim: EXIT code=%d dropped=%" PRIu32 "%s\n", result, dropped,
                result != 0 || dropped != 0u || runtime.i2c_abandoned ? " verdict=INCONCLUSIVE" : "");
    }
    return result;
}
