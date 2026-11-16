#include "tb_core.h"
#include "tb_test.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define REQUIRE(c) do { if (!(c)) { \
    fprintf(stderr, "%s:%d: required: %s errno=%d\n", __FILE__, __LINE__, #c, errno); \
    exit(1); \
} } while (0)

static struct {
    pid_t pid;
    int listener, peer, input, output, error;
    uint32_t next_seq;
    uint64_t line;
    tb_event_t events[128];
    size_t event_count;
} child = {.listener = -1, .peer = -1, .input = -1, .output = -1, .error = -1};

static uint64_t monotonic(void) {
    struct timespec stamp;
    REQUIRE(clock_gettime(CLOCK_MONOTONIC, &stamp) == 0);
    return (uint64_t)stamp.tv_sec * UINT64_C(1000000000) + (uint64_t)stamp.tv_nsec;
}

static void cleanup(void) {
    if (child.pid > 0) {
        (void)kill(child.pid, SIGKILL);
        while (waitpid(child.pid, NULL, 0) < 0 && errno == EINTR) {}
    }
    const int fds[] = {child.listener, child.peer, child.input, child.output, child.error};
    for (size_t i = 0; i < sizeof(fds) / sizeof(fds[0]); ++i)
        if (fds[i] >= 0) close(fds[i]);
}

static void ready(int fd, short events, uint64_t until) {
    for (;;) {
        uint64_t now = monotonic();
        REQUIRE(now < until);
        struct pollfd entry = {fd, events, 0};
        int result = poll(&entry, 1, (int)((until - now + 999999u) / 1000000u));
        if (result < 0 && errno == EINTR) continue;
        REQUIRE(result > 0 && (entry.revents & (events | POLLHUP)) != 0);
        return;
    }
}

static void transfer(int fd, void *buffer, size_t size, bool writing) {
    size_t at = 0;
    uint64_t until = monotonic() + UINT64_C(5000000000);
    while (at < size) {
        ready(fd, writing ? POLLOUT : POLLIN, until);
        ssize_t n = writing ? write(fd, (uint8_t *)buffer + at, size - at) :
                              read(fd, (uint8_t *)buffer + at, size - at);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        REQUIRE(n > 0);
        at += (size_t)n;
    }
}

static void start(const char *program, const char *binding, bool reconnect) {
    child.listener = socket(AF_INET, SOCK_STREAM, 0);
    REQUIRE(child.listener >= 0);
    REQUIRE(fcntl(child.listener, F_SETFD, FD_CLOEXEC) == 0);
    struct sockaddr_in address = {.sin_family = AF_INET};
    REQUIRE(inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) == 1);
    REQUIRE(bind(child.listener, (const struct sockaddr *)&address, sizeof(address)) == 0);
    REQUIRE(listen(child.listener, 2) == 0);
    socklen_t size = sizeof(address);
    REQUIRE(getsockname(child.listener, (struct sockaddr *)&address, &size) == 0);
    char port[8];
    (void)snprintf(port, sizeof(port), "%u", (unsigned)ntohs(address.sin_port));
    int input[2], output[2], error[2];
    REQUIRE(pipe(input) == 0 && pipe(output) == 0 && pipe(error) == 0);
    for (size_t i = 0; i < 2u; ++i) {
        REQUIRE(fcntl(input[i], F_SETFD, FD_CLOEXEC) == 0);
        REQUIRE(fcntl(output[i], F_SETFD, FD_CLOEXEC) == 0);
        REQUIRE(fcntl(error[i], F_SETFD, FD_CLOEXEC) == 0);
    }
    child.pid = fork();
    REQUIRE(child.pid >= 0);
    if (child.pid == 0) {
        if (dup2(input[0], STDIN_FILENO) < 0 || dup2(output[1], STDOUT_FILENO) < 0 ||
            dup2(error[1], STDERR_FILENO) < 0) _exit(125);
        if (binding == NULL)
            execl(program, program, "--host", "127.0.0.1", "--port", port, (char *)NULL);
        else if (reconnect)
            execl(program, program, "--host", "127.0.0.1", "--port", port,
                  "--hcsr04", binding, "--reconnect", (char *)NULL);
        else execl(program, program, "--host", "127.0.0.1", "--port", port,
                   "--hcsr04", binding, (char *)NULL);
        _exit(126);
    }
    close(input[0]); close(output[1]); close(error[1]);
    child.input = input[1]; child.output = output[0]; child.error = error[0];
}

static void accept_peer(void) {
    ready(child.listener, POLLIN, monotonic() + UINT64_C(5000000000));
    child.peer = accept(child.listener, NULL, NULL);
    REQUIRE(child.peer >= 0);
    REQUIRE(fcntl(child.peer, F_SETFD, FD_CLOEXEC) == 0);
}

static void send_frame(tb_link_frame_t frame) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t size = 0;
    REQUIRE(tb_link_encode(&frame, bytes, sizeof(bytes), &size) == TB_LINK_OK);
    transfer(child.peer, bytes, size, true);
}

static tb_link_frame_t frame(void) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    transfer(child.peer, bytes, TB_LINK_HEADER_SIZE, false);
    size_t payload = (size_t)bytes[16] | (size_t)bytes[17] << 8u;
    REQUIRE(payload <= TB_LINK_MAX_PAYLOAD);
    transfer(child.peer, bytes + TB_LINK_HEADER_SIZE, payload, false);
    tb_link_frame_t result;
    REQUIRE(tb_link_decode(bytes, TB_LINK_HEADER_SIZE + payload, &result) == TB_LINK_OK);
    if (result.type != TB_LINK_TIME_SYNC) TB_CHECK_EQ_U(result.seq, child.next_seq++);
    return result;
}

static void handshake(uint32_t capabilities, bool reconnect) {
    tb_link_frame_t hello = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO,
                             .payload.hello = {TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, capabilities}};
    send_frame(hello);
    tb_link_frame_t reply = frame();
    TB_CHECK_EQ_U(reply.type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(reply.payload.hello.capabilities, TB_CAP_ALL);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        reply = frame();
        TB_CHECK_EQ_U(reply.type, TB_LINK_GPIO_OUT);
        TB_CHECK_EQ_U(reply.payload.gpio_out.pin, pin);
        TB_CHECK_EQ_U(reply.payload.gpio_out.select,
                      reconnect && pin == 13 ? TB_SELECT_OUTPUT : TB_SELECT_INPUT);
    }
}

static uint64_t sync_target(void) {
    tb_link_frame_t request = {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC,
                               .seq = 991, .payload.time_sync = {TB_SYNC_REQUEST, 123}};
    send_frame(request);
    tb_link_frame_t reply = frame();
    TB_CHECK_EQ_U(reply.type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(reply.seq, 991);
    return reply.t_ns;
}

static uint64_t command(const char *text) {
    char buffer[256];
    (void)snprintf(buffer, sizeof(buffer), "%s\n", text);
    transfer(child.input, buffer, strlen(buffer), true);
    uint64_t until = monotonic() + UINT64_C(5000000000);
    for (;;) {
        size_t at = 0;
        do {
            REQUIRE(at + 1u < sizeof(buffer));
            ready(child.output, POLLIN, until);
            REQUIRE(read(child.output, buffer + at, 1) == 1);
        } while (buffer[at++] != '\n');
        buffer[at] = '\0';
        if (strncmp(buffer, "EVENT ", 6) == 0) {
            REQUIRE(child.event_count < 128u);
            tb_event_t *event = &child.events[child.event_count++];
            unsigned pin, edge, level;
            REQUIRE(sscanf(buffer, "EVENT %" SCNu32 " %" SCNu64 " %u %u %u %" SCNu64,
                           &event->owner, &event->token, &pin, &edge, &level, &event->t_ns) == 6);
            TB_CHECK_EQ_U(event->owner, 7);
            TB_CHECK_EQ_U(event->token, 99);
            TB_CHECK_EQ_U(pin, 25);
            event->level = (uint8_t)level;
            event->edge = (uint8_t)edge;
        } else {
            uint64_t line, value;
            unsigned status;
            REQUIRE(sscanf(buffer, "RESULT %" SCNu64 " %u %" SCNu64, &line, &status, &value) == 3);
            TB_CHECK_EQ_U(line, ++child.line);
            TB_CHECK_EQ_U(status, TB_OK);
            return value;
        }
    }
}

static void until_target(uint64_t target) {
    uint64_t deadline = monotonic() + UINT64_C(5000000000);
    while (command("NOW") < target) REQUIRE(monotonic() < deadline);
}

static void phys(uint8_t pin, uint32_t mm) {
    tb_link_frame_t update = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                              .seq = 731, .payload.phys = {pin, TB_PHYS_DISTANCE_MM, mm}};
    send_frame(update);
    (void)sync_target();
}

static uint64_t gpio(uint8_t level) {
    tb_link_frame_t result = frame();
    TB_CHECK_EQ_U(result.type, TB_LINK_GPIO_OUT);
    TB_CHECK_EQ_U(result.payload.gpio_out.pin, 13);
    TB_CHECK_EQ_U(result.payload.gpio_out.level, level);
    return result.t_ns;
}

static void configure_client(void) {
    (void)command("SELECT 13 1");
    (void)gpio(0);
    (void)command("EVENT 25 7 99 3");
}

static uint64_t trigger(void) {
    (void)command("WRITE 13 1");
    uint64_t high = gpio(1);
    until_target(high + 10000);
    (void)command("WRITE 13 0");
    return gpio(0);
}

static tb_link_frame_t notice(uint8_t level) {
    tb_link_frame_t result = frame();
    TB_CHECK_EQ_U(result.type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(result.payload.notice.kind, TB_NOTICE_INPUT_APPLIED);
    TB_CHECK_EQ_U(result.payload.notice.pin, 25);
    TB_CHECK_EQ_U(result.payload.notice.level, level);
    TB_CHECK_EQ_U(result.payload.notice.related_seq, 0);
    return result;
}

static void finish(int expected, const char *diagnostic) {
    char errors[4096];
    size_t size = 0;
    uint64_t until = monotonic() + UINT64_C(5000000000);
    for (;;) {
        ready(child.error, POLLIN, until);
        REQUIRE(size + 1u < sizeof(errors));
        ssize_t count = read(child.error, errors + size, sizeof(errors) - size - 1u);
        REQUIRE(count >= 0);
        if (count == 0) break;
        size += (size_t)count;
    }
    errors[size] = '\0';
    int status = 0;
    for (;;) {
        pid_t reaped = waitpid(child.pid, &status, WNOHANG);
        if (reaped == child.pid) break;
        REQUIRE((reaped == 0 || (reaped < 0 && errno == EINTR)) && monotonic() < until);
    }
    child.pid = 0;
    TB_CHECK(WIFEXITED(status));
    if (WIFEXITED(status)) TB_CHECK_EQ_U(WEXITSTATUS(status), expected);
    TB_CHECK(strstr(errors, "AddressSanitizer") == NULL);
    TB_CHECK(strstr(errors, "runtime error:") == NULL);
    TB_CHECK(strstr(errors, diagnostic) != NULL);
    if (tb_test_failures != 0) fprintf(stderr, "child stderr:\n%s", errors);
}

static void series(bool missing) {
    configure_client();
    const uint32_t distances[] = {20, 343, 1000, 4000};
    const uint64_t expected[] = {116618, 2000000, 5830904, 23323615};
    for (size_t d = 0; d < (missing ? 1u : 4u); ++d) {
        uint64_t minimum = UINT64_MAX, maximum = 0, max_error = 0, max_rise_lag = 0, max_fall_lag = 0;
        if (!missing) phys(13, distances[d]);
        for (size_t i = 0; i < (missing ? 1u : 10u); ++i) {
            size_t first_event = child.event_count;
            uint64_t low = trigger();
            tb_link_frame_t rise = notice(1);
            TB_CHECK(rise.t_ns >= low + TB_HCSR04_RISE_DELAY_NS);
            if (missing || d == 3u) TB_CHECK_EQ_U(command("READ 25"), 1);
            tb_link_frame_t fall = notice(0);
            TB_CHECK(fall.t_ns >= rise.t_ns);
            TB_CHECK_EQ_U(command("READ 25"), 0);
            uint64_t width = fall.t_ns - rise.t_ns;
            uint64_t wanted = missing ? UINT64_C(38000000) : expected[d];
            uint64_t rise_lag = rise.t_ns - low - TB_HCSR04_RISE_DELAY_NS;
            uint64_t fall_lag = fall.t_ns - rise.t_ns - wanted;
            if (rise_lag > max_rise_lag) max_rise_lag = rise_lag;
            if (fall_lag > max_fall_lag) max_fall_lag = fall_lag;
            uint64_t error = width > wanted ? width - wanted : wanted - width;
            if (width < minimum) minimum = width;
            if (width > maximum) maximum = width;
            if (error > max_error) max_error = error;
            /* Actual NOTICE width on macOS/AppleClang ASan+UBSan: 120 pulses
             * per distance had max error 0.814385 ms; a series concurrent with
             * qcc build reached 4.177385 ms. Use 5 ms for this POSIX scheduling
             * check; pure-core tests assert exact deadlines and overdue order.
             * The fall follows the actual rise even at 20 mm. */
            if (error > UINT64_C(5000000))
                fprintf(stderr, "ECHO_LATE width_ns=%" PRIu64 " rise_lag_ns=%" PRIu64
                        " fall_lag_ns=%" PRIu64 "\n", width, rise_lag, fall_lag);
            TB_CHECK(width >= wanted);
            TB_CHECK(error <= UINT64_C(5000000));
            TB_CHECK_EQ_U(child.event_count, first_event + 2u);
            TB_CHECK_EQ_U(child.events[first_event].t_ns, rise.t_ns);
            TB_CHECK_EQ_U(child.events[first_event].edge, TB_EDGE_RISING);
            TB_CHECK_EQ_U(child.events[first_event + 1u].t_ns, fall.t_ns);
            TB_CHECK_EQ_U(child.events[first_event + 1u].edge, TB_EDGE_FALLING);
        }
        printf("ECHO_SERIES mm=%" PRIu32 " n=%u min_ns=%" PRIu64 " max_ns=%" PRIu64
               " max_abs_error_ns=%" PRIu64 " max_rise_lag_ns=%" PRIu64 " max_fall_lag_ns=%" PRIu64
               "\n", missing ? 0u : distances[d], missing ? 1u : 10u,
               minimum, maximum, max_error, max_rise_lag, max_fall_lag);
    }
    (void)command("QUIT");
    finish(0, "EXIT code=0 dropped=0");
}

static void fault_test(void) {
    configure_client();
    phys(13, 343);
    tb_link_frame_t fault = {.version = TB_LINK_VERSION, .type = TB_LINK_FAULT,
                             .payload.fault = {TB_FAULT_GPIO, 25, 0, TB_FAULT_STUCK_LOW}};
    send_frame(fault);
    (void)sync_target();
    uint64_t low = trigger();
    until_target(low + 10000000);
    TB_CHECK_EQ_U(command("READ 25"), 0);
    (void)sync_target();
    TB_CHECK_EQ_U(child.event_count, 0);
    fault.payload.fault.kind = TB_FAULT_CLEAR;
    send_frame(fault);
    tb_link_frame_t applied = notice(0);
    TB_CHECK(applied.t_ns >= low + 10000000);
    (void)command("QUIT");
    finish(0, "EXIT code=0 dropped=0");
}

static void reset_test(void) {
    configure_client();
    phys(13, 4000);
    uint64_t low = trigger();
    (void)notice(1);
    close(child.peer); child.peer = -1;
    accept_peer();
    handshake(TB_CAP_ALL, true);
    until_target(low + 100000000);
    (void)sync_target();
    TB_CHECK_EQ_U(command("READ 25"), 0);
    TB_CHECK_EQ_U(child.event_count, 2);
    (void)command("QUIT");
    finish(0, "LINK_DISCONNECTED");
}

int main(int argc, char **argv) {
    REQUIRE(argc == 3);
    REQUIRE(atexit(cleanup) == 0);
    REQUIRE(signal(SIGPIPE, SIG_IGN) != SIG_ERR);
    const char *scenario = argv[2];
    const char *binding = strcmp(scenario, "no_option") == 0 ? NULL : "13:25";
    if (strncmp(scenario, "invalid_", 8) == 0) binding = scenario + 8;
    start(argv[1], binding, strcmp(scenario, "reset") == 0);
    if (strncmp(scenario, "invalid_", 8) == 0) {
        finish(64, "Usage:");
        return tb_test_result();
    }
    accept_peer();
    bool unnegotiated = strcmp(scenario, "unnegotiated") == 0;
    handshake(unnegotiated ? TB_CAP_GPIO : TB_CAP_ALL, false);
    if (strcmp(scenario, "series") == 0) series(false);
    else if (strcmp(scenario, "missing") == 0) series(true);
    else if (strcmp(scenario, "fault") == 0) fault_test();
    else if (strcmp(scenario, "reset") == 0) reset_test();
    else if (strcmp(scenario, "unconfigured") == 0 || strcmp(scenario, "no_option") == 0) {
        phys(strcmp(scenario, "no_option") == 0 ? 13 : 12, 100);
        (void)command("QUIT");
        finish(0, "RECEIVE_STATUS code=9 type=7");
    } else if (unnegotiated) {
        tb_link_frame_t update = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                                  .payload.phys = {13, TB_PHYS_DISTANCE_MM, 100}};
        send_frame(update);
        finish(76, "RECEIVE_STATUS code=7 type=7");
    } else if (strcmp(scenario, "unknown_kind") == 0) {
        tb_link_frame_t update = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                                  .payload.phys = {13, TB_PHYS_DISTANCE_MM, 100}};
        uint8_t bytes[TB_LINK_MAX_FRAME];
        size_t size = 0;
        REQUIRE(tb_link_encode(&update, bytes, sizeof(bytes), &size) == TB_LINK_OK);
        bytes[TB_LINK_HEADER_SIZE + 1u] = 2;
        transfer(child.peer, bytes, size, true);
        finish(76, "INVALID_FRAME codec=7");
    } else REQUIRE(false);
    return tb_test_result();
}
