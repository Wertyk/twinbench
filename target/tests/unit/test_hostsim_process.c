#include "hostsim.h"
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

static struct {
    pid_t pid;
    int listener, peer, input, output, error;
    int stdio_observer[2], stdio_flags[2];
    uint64_t command_number;
    char errors[32768];
    size_t error_size;
} child = {.listener = -1, .peer = -1, .input = -1, .output = -1, .error = -1,
           .stdio_observer = {-1, -1}};
static int child_wake[2] = {-1, -1};

#define REQUIRE(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "%s:%d: required: %s (errno=%d)\n", __FILE__, __LINE__, #condition, errno); \
        exit(1); \
    } \
} while (0)

static uint64_t monotonic(void) {
    struct timespec stamp;
    REQUIRE(clock_gettime(CLOCK_MONOTONIC, &stamp) == 0);
    return (uint64_t)stamp.tv_sec * UINT64_C(1000000000) + (uint64_t)stamp.tv_nsec;
}
static uint64_t deadline(void) { return monotonic() + UINT64_C(5000000000); }
static int remaining(uint64_t until) {
    uint64_t now = monotonic();
    REQUIRE(now < until);
    return (int)((until - now + UINT64_C(999999)) / UINT64_C(1000000));
}
static void wait_ready(int fd, short events, uint64_t until) {
    struct pollfd entry = {fd, events, 0};
    for (;;) {
        int ready = poll(&entry, 1, remaining(until));
        if (ready < 0 && errno == EINTR) continue;
        REQUIRE(ready > 0);
        REQUIRE((entry.revents & (events | POLLHUP)) != 0);
        return;
    }
}
static void set_flags(int fd, bool nonblock) {
    REQUIRE(fcntl(fd, F_SETFD, FD_CLOEXEC) == 0);
    if (nonblock) {
        int flags = fcntl(fd, F_GETFL);
        REQUIRE(flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0);
    }
}
static void child_signal(int number) {
    (void)number;
    int saved = errno;
    uint8_t byte = 1;
    ssize_t result = write(child_wake[1], &byte, 1);
    (void)result;
    errno = saved;
}
static void cleanup(void) {
    if (child.pid > 0) {
        (void)kill(child.pid, SIGKILL);
        while (waitpid(child.pid, NULL, 0) < 0 && errno == EINTR) {}
    }
    const int fds[] = {child.listener, child.peer, child.input, child.output, child.error,
                       child_wake[0], child_wake[1], child.stdio_observer[0], child.stdio_observer[1]};
    for (size_t i = 0; i < sizeof(fds) / sizeof(fds[0]); ++i)
        if (fds[i] >= 0) close(fds[i]);
}
static void write_all(int fd, const void *data, size_t size) {
    const uint8_t *bytes = data;
    uint64_t until = deadline();
    size_t count = 0;
    while (count < size) {
        wait_ready(fd, POLLOUT, until);
        ssize_t length = write(fd, bytes + count, size - count);
        if (length < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        REQUIRE(length > 0);
        count += (size_t)length;
    }
}
static void read_all(int fd, void *data, size_t size) {
    uint8_t *bytes = data;
    uint64_t until = deadline();
    size_t count = 0;
    while (count < size) {
        wait_ready(fd, POLLIN, until);
        ssize_t length = read(fd, bytes + count, size - count);
        if (length < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        REQUIRE(length > 0);
        count += (size_t)length;
    }
}
static void read_line(char *line, size_t capacity) {
    uint64_t until = deadline();
    for (size_t i = 0; i + 1u < capacity; ++i) {
        wait_ready(child.output, POLLIN, until);
        ssize_t result = read(child.output, line + i, 1);
        if (result < 0 && (errno == EINTR || errno == EAGAIN)) { --i; continue; }
        REQUIRE(result == 1);
        if (line[i] == '\n') { line[i] = '\0'; return; }
    }
    REQUIRE(false);
}
static void start(const char *program, bool reconnect, const char *timeout, const char *scenario) {
    child.listener = socket(AF_INET, SOCK_STREAM, 0);
    REQUIRE(child.listener >= 0);
    if (strncmp(scenario, "tx_overflow", 11) == 0) {
        int receive_buffer = 1024;
        REQUIRE(setsockopt(child.listener, SOL_SOCKET, SO_RCVBUF, &receive_buffer, sizeof(receive_buffer)) == 0);
    }
    set_flags(child.listener, true);
    struct sockaddr_in address = {.sin_family = AF_INET};
    REQUIRE(inet_pton(AF_INET, "127.0.0.1", &address.sin_addr) == 1);
    REQUIRE(bind(child.listener, (const struct sockaddr *)&address, sizeof(address)) == 0);
    REQUIRE(listen(child.listener, 4) == 0);
    socklen_t size = sizeof(address);
    REQUIRE(getsockname(child.listener, (struct sockaddr *)&address, &size) == 0);
    char port[8];
    (void)snprintf(port, sizeof(port), "%u", (unsigned)ntohs(address.sin_port));
    int input[2], output[2], error[2];
    REQUIRE(pipe(input) == 0 && pipe(output) == 0 && pipe(error) == 0);
    for (size_t i = 0; i < 2u; ++i) {
        set_flags(input[i], false); set_flags(output[i], false); set_flags(error[i], false);
    }
    /* macOS records the first pipe write in F_GETFL; stabilize it before taking the snapshot. */
    char primed;
    REQUIRE(write(output[1], "x", 1) == 1);
    REQUIRE(read(output[0], &primed, 1) == 1 && primed == 'x');
    if (strcmp(scenario, "flags_nonblock") == 0) {
        set_flags(input[0], true); set_flags(output[1], true);
    }
    if (strcmp(scenario, "stdin_null") == 0) {
        close(input[0]);
        input[0] = open("/dev/null", O_RDONLY);
        REQUIRE(input[0] >= 0);
        set_flags(input[0], false);
    }
    /* These dup descriptors observe the same open file descriptions as child stdio. */
    child.stdio_observer[0] = dup(input[0]);
    child.stdio_observer[1] = dup(output[1]);
    for (size_t i = 0; i < 2u; ++i) {
        REQUIRE(child.stdio_observer[i] >= 0);
        set_flags(child.stdio_observer[i], false);
        child.stdio_flags[i] = fcntl(child.stdio_observer[i], F_GETFL);
        REQUIRE(child.stdio_flags[i] >= 0);
    }
    child.pid = fork();
    REQUIRE(child.pid >= 0);
    if (child.pid == 0) {
        if (dup2(input[0], STDIN_FILENO) < 0 || dup2(output[1], STDOUT_FILENO) < 0 ||
            dup2(error[1], STDERR_FILENO) < 0) _exit(125);
        if (strcmp(scenario, "setup_error") == 0) close(STDOUT_FILENO);
        if (reconnect)
            execl(program, program, "--host", "127.0.0.1", "--port", port,
                  "--timeout-ms", timeout, "--reconnect", (char *)NULL);
        else execl(program, program, "--host", "127.0.0.1", "--port", port,
                   "--timeout-ms", timeout, (char *)NULL);
        _exit(126);
    }
    close(input[0]); close(output[1]); close(error[1]);
    child.input = input[1]; child.output = output[0]; child.error = error[0];
    set_flags(child.input, true); set_flags(child.output, true); set_flags(child.error, true);
}
static void accept_peer(void) {
    wait_ready(child.listener, POLLIN, deadline());
    child.peer = accept(child.listener, NULL, NULL);
    REQUIRE(child.peer >= 0);
    set_flags(child.peer, true);
}
static tb_link_frame_t hello(void) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO, .seq = 90};
    frame.payload.hello = (tb_link_hello_t){TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, TB_CAP_ALL};
    return frame;
}
static tb_link_frame_t input(uint32_t seq, uint8_t level, uint64_t time) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_IN, .seq = seq, .t_ns = time};
    frame.payload.gpio_in = (tb_link_gpio_in_t){20, level};
    return frame;
}
static void send_frame(const tb_link_frame_t *frame) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    REQUIRE(tb_link_encode(frame, bytes, sizeof(bytes), &written) == TB_LINK_OK);
    write_all(child.peer, bytes, written);
}
static void send_batch(const tb_link_frame_t *frames, size_t count) {
    uint8_t bytes[3u * TB_LINK_MAX_FRAME];
    size_t length = 0;
    REQUIRE(count <= 3u);
    for (size_t i = 0; i < count; ++i) {
        size_t written = 0;
        REQUIRE(tb_link_encode(&frames[i], bytes + length, sizeof(bytes) - length, &written) == TB_LINK_OK);
        length += written;
    }
    write_all(child.peer, bytes, length);
}
static tb_link_frame_t read_frame(void) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    tb_link_frame_t frame;
    read_all(child.peer, bytes, TB_LINK_HEADER_SIZE);
    size_t payload = (size_t)bytes[16] | ((size_t)bytes[17] << 8u);
    REQUIRE(payload <= TB_LINK_MAX_PAYLOAD);
    read_all(child.peer, bytes + TB_LINK_HEADER_SIZE, payload);
    REQUIRE(tb_link_decode(bytes, TB_LINK_HEADER_SIZE + payload, &frame) == TB_LINK_OK);
    return frame;
}
static uint32_t handshake(bool preserved) {
    tb_link_frame_t frame = hello();
    send_frame(&frame);
    frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(frame.payload.hello.role, TB_ROLE_TARGET);
    TB_CHECK_EQ_U(frame.payload.hello.capabilities, TB_CAP_GPIO | TB_CAP_PWM | TB_CAP_I2C | TB_CAP_PHYS | TB_CAP_FAULT);
    uint32_t first = frame.seq;
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        frame = read_frame();
        TB_CHECK_EQ_U(frame.type, TB_LINK_GPIO_OUT);
        TB_CHECK_EQ_U(frame.seq, first + 1u + pin);
        TB_CHECK_EQ_U(frame.payload.gpio_out.pin, pin);
        TB_CHECK_EQ_U(frame.payload.gpio_out.select, preserved && pin == 16 ? TB_SELECT_OUTPUT : TB_SELECT_INPUT);
        TB_CHECK_EQ_U(frame.payload.gpio_out.pull, preserved && pin == 20 ? TB_PULL_UP : TB_PULL_OFF);
        TB_CHECK_EQ_U(frame.payload.gpio_out.level, preserved && pin == 16 ? 1 : 0);
    }
    return first;
}
static uint64_t command(const char *text, tb_status_t expected) {
    write_all(child.input, text, strlen(text));
    write_all(child.input, "\n", 1);
    char line[256];
    read_line(line, sizeof(line));
    uint64_t number = 0, value = 0;
    unsigned status = 255;
    REQUIRE(sscanf(line, "RESULT %" SCNu64 " %u %" SCNu64, &number, &status, &value) == 3);
    ++child.command_number;
    TB_CHECK_EQ_U(number, child.command_number);
    TB_CHECK_EQ_U(status, expected);
    return value;
}
static tb_event_t event(uint8_t edge, uint8_t level) {
    char line[256];
    read_line(line, sizeof(line));
    tb_event_t result = {0};
    unsigned pin_value, edge_value, level_value;
    REQUIRE(sscanf(line, "EVENT %" SCNu32 " %" SCNu64 " %u %u %u %" SCNu64,
                   &result.owner, &result.token, &pin_value, &edge_value, &level_value, &result.t_ns) == 6);
    TB_CHECK_EQ_U(result.owner, 7);
    TB_CHECK_EQ_U(result.token, 99);
    TB_CHECK_EQ_U(pin_value, 20);
    TB_CHECK_EQ_U(edge_value, edge);
    TB_CHECK_EQ_U(level_value, level);
    result.pin = (uint8_t)pin_value; result.edge = (uint8_t)edge_value; result.level = (uint8_t)level_value;
    return result;
}
static void notice(uint32_t seq, uint8_t level, uint64_t earliest) {
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(frame.payload.notice.kind, TB_NOTICE_INPUT_APPLIED);
    TB_CHECK_EQ_U(frame.payload.notice.pin, 20);
    TB_CHECK_EQ_U(frame.payload.notice.level, level);
    TB_CHECK_EQ_U(frame.payload.notice.related_seq, seq);
    TB_CHECK(frame.t_ns >= earliest);
}
static void gpio_out(uint8_t pin_value, uint8_t level, uint8_t select, uint8_t pull) {
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_GPIO_OUT);
    TB_CHECK_EQ_U(frame.payload.gpio_out.pin, pin_value);
    TB_CHECK_EQ_U(frame.payload.gpio_out.level, level);
    TB_CHECK_EQ_U(frame.payload.gpio_out.select, select);
    TB_CHECK_EQ_U(frame.payload.gpio_out.pull, pull);
}
static void setup_button(void) {
    (void)command("SELECT 20 0", TB_OK);
    (void)command("PUD 20 2", TB_OK);
    gpio_out(20, 0, TB_SELECT_INPUT, TB_PULL_UP);
    notice(0, 1, 0);
    (void)command("EVENT 20 7 99 3", TB_OK);
    (void)command("SELECT 16 1", TB_OK);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    (void)command("WRITE 16 0", TB_OK);
}
static void drain_errors(void) {
    for (;;) {
        REQUIRE(child.error_size + 1u < sizeof(child.errors));
        ssize_t length = read(child.error, child.errors + child.error_size,
                              sizeof(child.errors) - child.error_size - 1u);
        if (length > 0) child.error_size += (size_t)length;
        else if (length < 0 && errno == EINTR) continue;
        else {
            REQUIRE(length == 0 || errno == EAGAIN || errno == EWOULDBLOCK);
            break;
        }
    }
    child.errors[child.error_size] = '\0';
}
static void finish(int expected) {
    uint64_t until = deadline();
    int status = 0;
    for (;;) {
        pid_t reaped = waitpid(child.pid, &status, WNOHANG);
        if (reaped == child.pid) break;
        REQUIRE(reaped == 0 || (reaped < 0 && errno == EINTR));
        struct pollfd entries[] = {{child_wake[0], POLLIN, 0}, {child.error, POLLIN, 0}};
        int ready = poll(entries, 2, remaining(until));
        if (ready < 0 && errno == EINTR) continue;
        REQUIRE(ready > 0);
        if (entries[0].revents != 0) {
            uint8_t bytes[32];
            ssize_t count = read(child_wake[0], bytes, sizeof(bytes));
            REQUIRE(count > 0 || errno == EAGAIN);
        }
        if (entries[1].revents != 0) drain_errors();
    }
    child.pid = 0;
    drain_errors();
    for (size_t i = 0; i < 2u; ++i) {
        int flags = fcntl(child.stdio_observer[i], F_GETFL);
        REQUIRE(flags >= 0);
        TB_CHECK_EQ_U(flags, child.stdio_flags[i]);
    }
    TB_CHECK(WIFEXITED(status));
    if (WIFEXITED(status)) TB_CHECK_EQ_U(WEXITSTATUS(status), expected);
    TB_CHECK(strstr(child.errors, "AddressSanitizer") == NULL);
    TB_CHECK(strstr(child.errors, "runtime error:") == NULL);
    if (!WIFEXITED(status) || WEXITSTATUS(status) != expected || tb_test_failures != 0)
        fprintf(stderr, "child stderr:\n%s", child.errors);
}
static void quit(void) { (void)command("QUIT", TB_OK); finish(0); }

static void late_inputs_test(void) {
    (void)handshake(false);
    TB_CHECK(command("NOW", TB_OK) > 100u);
    tb_link_frame_t frames[] = {input(301, TB_INPUT_HIGH, 100), input(302, TB_INPUT_LOW, 0)};
    send_batch(frames, 2);
    notice(301, 1, 0);
    notice(302, 0, 0);
    TB_CHECK_EQ_U(command("READ 20", TB_OK), 0);
    quit();
}
static void late_sync_test(void) {
    (void)handshake(false);
    TB_CHECK(command("NOW", TB_OK) > 100u);
    tb_link_frame_t frames[] = {input(301, TB_INPUT_HIGH, 100),
        {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = 700,
         .payload.time_sync = {TB_SYNC_REQUEST, 900}}};
    send_batch(frames, 2);
    notice(301, 1, 0);
    tb_link_frame_t sync = read_frame();
    TB_CHECK_EQ_U(sync.type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(sync.seq, 700);
    TB_CHECK_EQ_U(sync.payload.time_sync.host_ns, 900);
    TB_CHECK_EQ_U(command("READ 20", TB_OK), 1);
    quit();
}
static size_t occurrences(const char *text, const char *needle) {
    size_t count = 0;
    for (const char *match = strstr(text, needle); match != NULL; match = strstr(match + 1, needle))
        ++count;
    return count;
}
static void retry_log(void) {
    if (occurrences(child.errors, "CONNECT_RETRY ") != 1u) fprintf(stderr, "%s", child.errors);
    TB_CHECK_EQ_U(occurrences(child.errors, "CONNECT_RETRY "), 1);
    const char *summary = strstr(child.errors, "CONNECT_RETRY ");
    if (summary != NULL) {
        size_t attempts = 0;
        TB_CHECK(sscanf(summary, "CONNECT_RETRY attempts=%zu", &attempts) == 1);
        TB_CHECK(attempts > 1u);
    }
    TB_CHECK_EQ_U(occurrences(child.errors, "CONNECT_TIMEOUT "), 1);
}

static void led_button(void) {
    (void)handshake(false);
    setup_button();
    tb_link_frame_t frame = input(101, TB_INPUT_LOW, 0);
    send_frame(&frame);
    tb_event_t pressed = event(TB_EDGE_FALLING, 0);
    notice(101, 0, pressed.t_ns);
    (void)command("WRITE 16 1", TB_OK);
    gpio_out(16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF);
    frame = input(102, TB_INPUT_RELEASE, 0);
    send_frame(&frame);
    (void)event(TB_EDGE_RISING, 1);
    notice(102, 1, 0);
    (void)command("WRITE 16 0", TB_OK);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
}
static void reconnect_test(void) {
    uint32_t first = handshake(false);
    setup_button();
    (void)command("WRITE 16 1", TB_OK);
    gpio_out(16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF);
    (void)command("PWM_SETUP 16 1024 50 1", TB_OK);
    tb_link_frame_t pwm = read_frame();
    TB_CHECK_EQ_U(pwm.type, TB_LINK_PWM);
    tb_link_frame_t frame = input(101, TB_INPUT_LOW, 0);
    send_frame(&frame);
    (void)event(TB_EDGE_FALLING, 0);
    tb_link_frame_t last = read_frame();
    TB_CHECK_EQ_U(last.type, TB_LINK_NOTICE);
    frame = input(102, TB_INPUT_LOW, UINT64_MAX);
    send_frame(&frame);
    /* TIME_SYNC acknowledges that the future input has reached the shell. */
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = 400,
                              .payload.time_sync = {TB_SYNC_REQUEST, 800}};
    send_frame(&frame);
    tb_link_frame_t sync = read_frame();
    TB_CHECK_EQ_U(sync.type, TB_LINK_TIME_SYNC);
    close(child.peer); child.peer = -1;
    (void)event(TB_EDGE_RISING, 1);
    accept_peer();
    uint32_t second = handshake(true);
    TB_CHECK(second > first);
    TB_CHECK_EQ_U(second, last.seq + 1u);
    pwm = read_frame();
    TB_CHECK_EQ_U(pwm.type, TB_LINK_PWM);
    TB_CHECK_EQ_U(pwm.payload.pwm.frequency_hz, 50);
    TB_CHECK_EQ_U(command("READ 20", TB_OK), 1);
    (void)command("EVENT 20 7 99 3", TB_EBUSY);
    frame = input(103, TB_INPUT_LOW, 0);
    send_frame(&frame);
    (void)event(TB_EDGE_FALLING, 0);
    notice(103, 0, 0);
    frame = input(104, TB_INPUT_RELEASE, 0);
    send_frame(&frame);
    (void)event(TB_EDGE_RISING, 1);
    notice(104, 1, 0);
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
}
static void deferred_test(void) {
    (void)handshake(false);
    setup_button();
    uint64_t now = command("NOW", TB_OK);
    uint64_t early = now + UINT64_C(300000000);
    uint64_t late = early + UINT64_C(100000000);
    tb_link_frame_t frame = input(201, TB_INPUT_HIGH, late);
    send_frame(&frame);
    frame = input(202, TB_INPUT_LOW, early); send_frame(&frame);
    frame = input(203, TB_INPUT_HIGH, early); send_frame(&frame);
    frame = input(204, TB_INPUT_LOW, early); send_frame(&frame);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = 500,
                              .payload.time_sync = {TB_SYNC_REQUEST, 900}};
    send_frame(&frame);
    tb_link_frame_t sync = read_frame();
    TB_CHECK_EQ_U(sync.type, TB_LINK_TIME_SYNC);
    TB_CHECK(sync.t_ns < early);
    TB_CHECK_EQ_U(command("READ 20", TB_OK), 1);
    notice(202, 0, early); notice(203, 1, early); notice(204, 0, early); notice(201, 1, late);
    tb_event_t events[4];
    events[0] = event(TB_EDGE_FALLING, 0); events[1] = event(TB_EDGE_RISING, 1);
    events[2] = event(TB_EDGE_FALLING, 0); events[3] = event(TB_EDGE_RISING, 1);
    for (size_t i = 0; i < 4u; ++i) {
        TB_CHECK(events[i].t_ns >= (i == 3u ? late : early));
        if (i > 0u) TB_CHECK(events[i].t_ns >= events[i - 1u].t_ns);
    }
    quit();
}
static void recoverable_test(void) {
    (void)handshake(false);
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                             .seq = 800, .payload.i2c_resp = {TB_I2C_NAK, 0, {0}}};
    send_frame(&frame);
    frame.type = TB_LINK_PHYS;
    frame.payload.phys = (tb_link_phys_t){20, TB_PHYS_DISTANCE_MM, 100}; send_frame(&frame);
    frame.type = TB_LINK_FAULT;
    frame.payload.fault = (tb_link_fault_t){TB_FAULT_GPIO, 20, 0, TB_FAULT_CLEAR}; send_frame(&frame);
    frame.type = TB_LINK_TIME_SYNC;
    frame.payload.time_sync = (tb_link_time_sync_t){TB_SYNC_REQUEST, 123}; send_frame(&frame);
    frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(frame.seq, 800);
    TB_CHECK_EQ_U(frame.payload.time_sync.host_ns, 123);
    quit();
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=4") != NULL);
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=9") != NULL);
}
static void version_test(void) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    tb_link_frame_t frame = hello();
    REQUIRE(tb_link_encode(&frame, bytes, sizeof(bytes), &written) == TB_LINK_OK);
    bytes[2] = TB_LINK_VERSION + 1u;
    write_all(child.peer, bytes, written);
    finish(76);
    TB_CHECK(strstr(child.errors, "INCOMPATIBLE_VERSION received=2 supported=1") != NULL);
}
static void framing_test(void) {
    tb_link_frame_t frame = hello();
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    REQUIRE(tb_link_encode(&frame, bytes, sizeof(bytes), &written) == TB_LINK_OK);
    write_all(child.peer, bytes, 5);
    /* Commands work while only a fragment of a frame has arrived. */
    TB_CHECK(command("NOW", TB_OK) > 0);
    write_all(child.peer, bytes + 5, written - 5u);
    frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_HELLO);
    for (uint8_t i = 0; i < TB_GPIO_COUNT; ++i) {
        frame = read_frame(); TB_CHECK_EQ_U(frame.type, TB_LINK_GPIO_OUT);
    }
    frame = input(300, TB_INPUT_LOW, 0);
    send_frame(&frame);
    notice(300, 0, 0);
    frame = hello(); send_frame(&frame);
    finish(76);
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=7") != NULL);
}
static void commands_test(void) {
    (void)handshake(false);
    (void)command("WRITE 256 1", TB_EINVAL);
    char too_long[TB_HOSTSIM_LINE_CAPACITY + 100u];
    memset(too_long, 'x', sizeof(too_long)); too_long[sizeof(too_long) - 1u] = '\0';
    (void)command(too_long, TB_EINVAL);
    TB_CHECK_EQ_U(command("READ 16", TB_OK), 0);
    write_all(child.input, "NOW", 3);
    close(child.input); child.input = -1;
    char line[256]; read_line(line, sizeof(line));
    TB_CHECK(strncmp(line, "RESULT 4 0 ", 11) == 0);
    REQUIRE(kill(child.pid, SIGTERM) == 0);
    finish(143);
}
static bool overflow_result(uint64_t until) {
    char line[128];
    for (size_t i = 0; i + 1u < sizeof(line); ++i) {
        wait_ready(child.output, POLLIN, until);
        ssize_t count = read(child.output, line + i, 1);
        if (count < 0 && (errno == EINTR || errno == EAGAIN)) { --i; continue; }
        if (count == 0) { REQUIRE(i == 0); return false; }
        REQUIRE(count == 1);
        if (line[i] == '\n') {
            line[i] = '\0';
            uint64_t number = 0, value = 0;
            unsigned status = 255;
            REQUIRE(sscanf(line, "RESULT %" SCNu64 " %u %" SCNu64, &number, &status, &value) == 3);
            TB_CHECK_EQ_U(number, ++child.command_number);
            TB_CHECK_EQ_U(status, TB_OK);
            return true;
        }
    }
    REQUIRE(false);
    return false;
}
static bool overflow_burst(const char *bytes, size_t size, uint64_t until) {
    size_t sent = 0;
    while (sent < size) {
        REQUIRE(monotonic() < until);
        ssize_t count = write(child.input, bytes + sent, size - sent);
        if (count > 0) sent += (size_t)count;
        else if (count < 0 && errno == EPIPE) return false;
        else if (count < 0 && errno == EINTR) continue;
        else {
            REQUIRE(count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK));
            struct pollfd item = {child.input, POLLOUT, 0};
            int ready = poll(&item, 1, remaining(until));
            if (ready < 0 && errno == EINTR) continue;
            REQUIRE(ready > 0);
            if ((item.revents & (POLLERR | POLLHUP)) != 0) return false;
        }
    }
    return true;
}
static void old_session_prefix(uint32_t expected, uint32_t first, uint32_t rejected) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t used = 0, needed = TB_LINK_HEADER_SIZE;
    uint64_t until = deadline();
    for (;;) {
        wait_ready(child.peer, POLLIN, until);
        ssize_t count = recv(child.peer, bytes + used, needed - used, 0);
        if (count < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (count == 0 || (count < 0 && errno == ECONNRESET)) break;
        REQUIRE(count > 0);
        used += (size_t)count;
        if (used != needed) continue;
        if (needed == TB_LINK_HEADER_SIZE) {
            needed += (size_t)bytes[16] | ((size_t)bytes[17] << 8u);
            REQUIRE(needed <= sizeof(bytes));
            if (used != needed) continue;
        }
        tb_link_frame_t frame;
        REQUIRE(tb_link_decode(bytes, used, &frame) == TB_LINK_OK);
        TB_CHECK_EQ_U(frame.seq, expected);
        TB_CHECK((uint32_t)(frame.seq - first) < (uint32_t)(rejected - first));
        ++expected;
        used = 0;
        needed = TB_LINK_HEADER_SIZE;
    }
    if (used >= 8u) {
        uint32_t seq = (uint32_t)bytes[4] | ((uint32_t)bytes[5] << 8u) |
                       ((uint32_t)bytes[6] << 16u) | ((uint32_t)bytes[7] << 24u);
        TB_CHECK_EQ_U(seq, expected);
        TB_CHECK((uint32_t)(seq - first) < (uint32_t)(rejected - first));
    }
}
static void tx_overflow_test(bool reconnect) {
    uint32_t first = handshake(false);
    (void)command("SELECT 16 1", TB_OK);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    char burst[257] = {0};
    for (size_t i = 0; i < 16u; ++i) strcat(burst, "PUD 1 2\nPUD 1 1\n");
    REQUIRE((long)strlen(burst) <= fpathconf(child.input, _PC_PIPE_BUF));
    uint64_t until = deadline();
    bool stopped = false;
    /* Stop reading TCP and observe a real loss, regardless of stdin read boundaries. */
    while (!stopped && overflow_burst(burst, strlen(burst), until)) {
        for (size_t i = 0; i < 32u; ++i) {
            if (!overflow_result(until)) { stopped = true; break; }
        }
        if (stopped) break;
        if (reconnect && command("DROPPED", TB_OK) > 0) break;
        drain_errors();
        if (strstr(child.errors, "TB_LINK_TX_OVERFLOW ") != NULL) break;
    }
    if (!reconnect) finish(74);
    else {
        (void)command("WRITE 16 1", TB_OK);
        TB_CHECK(command("DROPPED", TB_OK) > 0);
        drain_errors();
    }
    const char *failure = strstr(child.errors, "TB_LINK_TX_OVERFLOW ");
    REQUIRE(failure != NULL);
    uint32_t dropped = 0, rejected = 0;
    REQUIRE(sscanf(failure, "TB_LINK_TX_OVERFLOW dropped=%" SCNu32 " first_seq=%" SCNu32,
                   &dropped, &rejected) == 2);
    TB_CHECK(dropped > 0);
    old_session_prefix(first + 1u + TB_GPIO_COUNT + 1u, first, rejected);
    close(child.peer); child.peer = -1;
    if (reconnect) {
        accept_peer();
        tb_link_frame_t frame = hello();
        send_frame(&frame);
        frame = read_frame();
        TB_CHECK_EQ_U(frame.type, TB_LINK_HELLO);
        TB_CHECK((uint32_t)(frame.seq - first) > (uint32_t)(rejected - first));
        for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
            frame = read_frame();
            TB_CHECK_EQ_U(frame.type, TB_LINK_GPIO_OUT);
            if (pin == 16) TB_CHECK_EQ_U(frame.payload.gpio_out.level, 1);
        }
        TB_CHECK(command("DROPPED", TB_OK) > 0);
        quit();
    }
    TB_CHECK(strstr(child.errors, "LINK_DISCONNECTED code=74 verdict=INCONCLUSIVE") != NULL);
}
static tb_link_frame_t sync_request(uint32_t seq) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = seq,
                            .payload.time_sync = {TB_SYNC_REQUEST, 123456}};
    return frame;
}
static void sync_reply(uint32_t seq) {
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(frame.seq, seq);
    TB_CHECK_EQ_U(frame.payload.time_sync.mode, TB_SYNC_RESPONSE);
}
static void frame_timeout_test(bool reconnect, bool payload, bool prehello) {
    uint32_t first = 0;
    uint64_t due = 0;
    if (!prehello) {
        first = handshake(false);
        setup_button();
        (void)command("WRITE 16 1", TB_OK);
        gpio_out(16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF);
        tb_link_frame_t frame = input(601, TB_INPUT_LOW, 0);
        send_frame(&frame);
        (void)event(TB_EDGE_FALLING, 0);
        notice(601, 0, 0);
        due = command("NOW", TB_OK) + UINT64_C(1200000000);
        frame = input(602, TB_INPUT_LOW, payload ? due : UINT64_MAX);
        send_frame(&frame);
        frame = sync_request(700);
        send_frame(&frame);
        sync_reply(700);
    }
    tb_link_frame_t frame = prehello ? hello() : sync_request(701);
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t size = 0;
    REQUIRE(tb_link_encode(&frame, bytes, sizeof(bytes), &size) == TB_LINK_OK);
    uint64_t started = monotonic();
    write_all(child.peer, bytes, 5);
    if (!prehello) TB_CHECK_EQ_U(command("READ 20", TB_OK), 0);
    else TB_CHECK(command("NOW", TB_OK) > 0);
    if (payload) {
        /* A scheduled NOTICE gates the next fragment without sleeping; later bytes
           must not restart the deadline that began with the first header fragment. */
        notice(602, 0, due);
        write_all(child.peer, bytes + 5, TB_LINK_HEADER_SIZE + 1u - 5u);
    }
    wait_ready(child.peer, POLLIN, started + UINT64_C(2800000000));
    ssize_t count = recv(child.peer, bytes, sizeof(bytes), 0);
    REQUIRE(count == 0 || (count == -1 && errno == ECONNRESET));
    TB_CHECK(monotonic() - started >= UINT64_C(1800000000));
    if (!prehello) (void)event(TB_EDGE_RISING, 1);
    close(child.peer); child.peer = -1;
    if (reconnect) {
        accept_peer();
        TB_CHECK(handshake(true) > first);
        TB_CHECK_EQ_U(command("READ 20", TB_OK), 1);
        (void)command("EVENT 20 7 99 3", TB_EBUSY);
        frame = sync_request(702);
        send_frame(&frame);
        sync_reply(702);
        quit();
    } else finish(74);
    TB_CHECK_EQ_U(occurrences(child.errors, "TB_LINK_FRAME_TIMEOUT "), 1);
    TB_CHECK(strstr(child.errors, payload ? "received=19 needed=27 INCONCLUSIVE" :
                                          "received=5 needed=18 INCONCLUSIVE") != NULL);
}
static void frame_idle_test(void) {
    (void)handshake(false);
    uint64_t now = command("NOW", TB_OK);
    tb_link_frame_t frames[] = {input(801, TB_INPUT_LOW, now + UINT64_C(1000000000)),
                                input(802, TB_INPUT_HIGH, now + UINT64_C(3300000000))};
    send_batch(frames, 2);
    tb_link_frame_t frame = sync_request(800);
    send_frame(&frame);
    sync_reply(800);
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t size = 0;
    frame = sync_request(803);
    REQUIRE(tb_link_encode(&frame, bytes, sizeof(bytes), &size) == TB_LINK_OK);
    write_all(child.peer, bytes, 5);
    notice(801, 0, frames[0].t_ns);
    write_all(child.peer, bytes + 5, size - 5u);
    sync_reply(803);
    /* Complete assembly disarms the old deadline; idle exceeds two seconds. */
    notice(802, 1, frames[1].t_ns);
    frame = sync_request(804);
    send_frame(&frame);
    sync_reply(804);
    quit();
    TB_CHECK(strstr(child.errors, "TB_LINK_FRAME_TIMEOUT") == NULL);
}
static void i2c_result(uint32_t seq, const tb_i2c_response_t *response) {
    char line[TB_HOSTSIM_LINE_CAPACITY], expected[TB_HOSTSIM_LINE_CAPACITY];
    char hex[TB_I2C_MAX_DATA * 2u + 1u];
    for (size_t i = 0; i < response->read_len; ++i)
        (void)snprintf(hex + 2u * i, 3, "%02x", (unsigned)response->data[i]);
    hex[response->read_len * 2u] = '\0';
    (void)snprintf(expected, sizeof(expected), "I2C_RESULT %" PRIu32 " %u %u %s", seq,
                   (unsigned)response->status, (unsigned)response->read_len,
                   response->read_len == 0u ? "-" : hex);
    read_line(line, sizeof(line));
    TB_CHECK(strcmp(line, expected) == 0);
}
static void send_fault(uint8_t scope, uint8_t resource, uint8_t address, uint8_t kind) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_FAULT,
                            .seq = 901, .t_ns = UINT64_MAX,
                            .payload.fault = {scope, resource, address, kind}};
    send_frame(&frame);
}
static void fault_barrier(void) {
    tb_link_frame_t frame = sync_request(902);
    send_frame(&frame);
    sync_reply(902);
}
static void fault_stuck_test(void) {
    (void)handshake(false);
    (void)command("SELECT 16 1", TB_OK);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    send_fault(TB_FAULT_GPIO, 16, 0, TB_FAULT_STUCK_LOW);
    fault_barrier();
    (void)command("WRITE 16 1", TB_OK);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    TB_CHECK_EQ_U(command("READ 16", TB_OK), 0);
    send_fault(TB_FAULT_GPIO, 16, 0, TB_FAULT_CLEAR);
    gpio_out(16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF);
    TB_CHECK_EQ_U(command("READ 16", TB_OK), 1);
    send_fault(TB_FAULT_GPIO, 16, 0, TB_FAULT_STUCK_HIGH);
    fault_barrier();
    (void)command("WRITE 16 0", TB_OK);
    gpio_out(16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF);
    TB_CHECK_EQ_U(command("READ 16", TB_OK), 1);
    send_fault(TB_FAULT_GPIO, 16, 0, TB_FAULT_CLEAR);
    gpio_out(16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF);
    TB_CHECK_EQ_U(command("READ 16", TB_OK), 0);
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
}
static void fault_nak_test(void) {
    uint32_t first = handshake(false);
    send_fault(TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    fault_barrier();
    const tb_i2c_response_t nak = {.status = TB_I2C_NAK};
    for (size_t i = 0; i < TB_I2C_MAX_PENDING + 2u; ++i) {
        uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 4000000000 2", TB_OK);
        i2c_result(seq, &nak);
        /* The next frame is sync: no request or timeout NOTICE was sent. */
        fault_barrier();
    }
    send_fault(TB_FAULT_I2C, 1, 68, TB_FAULT_CLEAR);
    fault_barrier();
    uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 4000000000 2", TB_OK);
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(frame.seq, seq);
    TB_CHECK_EQ_U(frame.seq, first + 1u + TB_GPIO_COUNT);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                            .seq = seq, .payload.i2c_resp = {.status = TB_I2C_NAK}};
    send_frame(&frame);
    i2c_result(seq, &nak);
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
}
static void fault_disconnect_test(void) {
    (void)handshake(false);
    uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 4000000000 2", TB_OK);
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    uint32_t other = (uint32_t)command("I2C_RECV 2 68 1 4000000000 2", TB_OK);
    frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    send_fault(TB_FAULT_I2C, 1, 68, TB_FAULT_DISCONNECT);
    const tb_i2c_response_t nak = {.status = TB_I2C_NAK};
    i2c_result(seq, &nak);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                            .seq = seq, .payload.i2c_resp = {.status = TB_I2C_OK, .read_len = 2}};
    send_frame(&frame);
    fault_barrier();
    frame.seq = other;
    send_frame(&frame);
    i2c_result(other, &frame.payload.i2c_resp);
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=4 type=6") != NULL);
}
static void fault_deferred_test(void) {
    (void)handshake(false);
    setup_button();
    tb_link_frame_t frame = input(910, TB_INPUT_LOW, 0);
    send_frame(&frame);
    (void)event(TB_EDGE_FALLING, 0);
    notice(910, 0, 0);
    frame = sync_request(911);
    send_frame(&frame);
    tb_link_frame_t before = read_frame();
    TB_CHECK_EQ_U(before.type, TB_LINK_TIME_SYNC);
    uint64_t due = before.t_ns + UINT64_C(300000000);
    tb_link_frame_t frames[] = {
        input(912, TB_INPUT_RELEASE, due),
        {.version = TB_LINK_VERSION, .type = TB_LINK_FAULT, .seq = 913, .t_ns = UINT64_MAX,
         .payload.fault = {TB_FAULT_GPIO, 20, 0, TB_FAULT_DISCONNECT}},
        {.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_IN, .seq = 914, .t_ns = due,
         .payload.gpio_in = {21, TB_INPUT_HIGH}}
    };
    send_batch(frames, sizeof(frames) / sizeof(frames[0]));
    frame = sync_request(915);
    send_frame(&frame);
    (void)event(TB_EDGE_RISING, 1);
    tb_link_frame_t after = read_frame();
    TB_CHECK_EQ_U(after.type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(after.seq, 915);
    TB_CHECK(before.t_ns <= after.t_ns && after.t_ns < due);
    /* A later input at the same deadline proves the queued RELEASE was processed. */
    tb_link_frame_t marker = read_frame();
    TB_CHECK_EQ_U(marker.type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(marker.payload.notice.kind, TB_NOTICE_INPUT_APPLIED);
    TB_CHECK_EQ_U(marker.payload.notice.pin, 21);
    TB_CHECK_EQ_U(marker.payload.notice.related_seq, 914);
    TB_CHECK(marker.t_ns >= due);
    send_fault(TB_FAULT_GPIO, 20, 0, TB_FAULT_CLEAR);
    notice(912, 1, marker.t_ns);
    /* A phantom edge would precede RESULT and fail the command dispatcher. */
    TB_CHECK_EQ_U(command("READ 20", TB_OK), 1);
    fault_barrier();
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
}
static void i2c_abandoned(uint32_t seq) {
    char line[128], expected[128];
    (void)snprintf(expected, sizeof(expected), "I2C_ABANDONED %" PRIu32 " verdict=INCONCLUSIVE", seq);
    read_line(line, sizeof(line));
    TB_CHECK(strcmp(line, expected) == 0);
}
static void stdout_eof(void) {
    close(child.stdio_observer[1]);
    child.stdio_observer[1] = -1;
    wait_ready(child.output, POLLIN, deadline());
    char byte;
    TB_CHECK_EQ_U(read(child.output, &byte, 1), 0);
}
static uint32_t begin_cancel_request(void) {
    uint32_t seq = (uint32_t)command("I2C_SENDRECV 1 68 1 4000000000 6 2c06", TB_OK);
    REQUIRE(tb_test_failures == 0);
    tb_link_frame_t request = read_frame();
    TB_CHECK_EQ_U(request.type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(request.seq, seq);
    return seq;
}
static void cancel_request(uint32_t seq, tb_status_t expected) {
    char line[64];
    (void)snprintf(line, sizeof(line), " \tI2C_CANCEL %" PRIu32 "\r", seq);
    TB_CHECK_EQ_U(command(line, expected), expected == TB_OK ? seq : 0);
}
static void cancel_finish(void) {
    TB_CHECK_EQ_U(command("DROPPED", TB_OK), 0);
    quit();
    stdout_eof();
    TB_CHECK(strstr(child.errors, "verdict=INCONCLUSIVE") == NULL);
}
static void i2c_cancel_test(void) {
    (void)handshake(false);
    uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 1000000000 6", TB_OK);
    tb_link_frame_t request = read_frame();
    TB_CHECK_EQ_U(request.type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(request.seq, seq);
    cancel_request(seq, TB_OK);
    cancel_request(seq, TB_ENOENT);
    /* A scheduled input proves processing past the cancelled deadline without sleeping. */
    tb_link_frame_t frame = input(905, TB_INPUT_HIGH, request.t_ns + UINT64_C(1000000000));
    send_frame(&frame);
    tb_link_frame_t observed = read_frame();
    TB_CHECK_EQ_U(observed.type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(observed.seq, seq + 1u);
    TB_CHECK_EQ_U(observed.payload.notice.kind, TB_NOTICE_INPUT_APPLIED);
    TB_CHECK_EQ_U(observed.payload.notice.related_seq, 905);
    TB_CHECK(observed.t_ns >= frame.t_ns);
    cancel_finish();
}
static void i2c_cancel_unknown_test(void) {
    (void)handshake(false);
    const char *invalid[] = {"I2C_CANCEL", "I2C_CANCEL -1", "I2C_CANCEL +1",
        "I2C_CANCEL 4294967296", "I2C_CANCEL 1x", "I2C_CANCEL 1 2"};
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i)
        TB_CHECK_EQ_U(command(invalid[i], TB_EINVAL), 0);
    cancel_request(UINT32_MAX, TB_ENOENT);
    cancel_request(0, TB_ENOENT);
    uint32_t seq = begin_cancel_request();
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                            .seq = seq, .payload.i2c_resp = {.status = TB_I2C_NAK}};
    send_frame(&frame);
    i2c_result(seq, &frame.payload.i2c_resp);
    cancel_request(seq, TB_ENOENT);
    frame = sync_request(906);
    send_frame(&frame);
    sync_reply(906);
    cancel_finish();
}
static void i2c_cancel_late_test(void) {
    (void)handshake(false);
    uint32_t seq = begin_cancel_request();
    cancel_request(seq, TB_OK);
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                            .seq = seq, .payload.i2c_resp = {.status = TB_I2C_OK, .read_len = 6}};
    send_frame(&frame);
    frame = sync_request(907);
    send_frame(&frame);
    sync_reply(907);
    uint32_t next = begin_cancel_request();
    frame.type = TB_LINK_I2C_XFER_RESP;
    frame.seq = next;
    frame.payload.i2c_resp = (tb_i2c_response_t){.status = TB_I2C_OK, .read_len = 6};
    send_frame(&frame);
    i2c_result(next, &frame.payload.i2c_resp);
    cancel_finish();
    char diagnostic[96];
    (void)snprintf(diagnostic, sizeof(diagnostic), "RECEIVE_STATUS code=%u type=%u seq=%" PRIu32,
                   (unsigned)TB_ENOENT, (unsigned)TB_LINK_I2C_XFER_RESP, seq);
    TB_CHECK(strstr(child.errors, diagnostic) != NULL);
}
static void i2c_cancel_slot_free_test(void) {
    (void)handshake(false);
    uint32_t seq[TB_I2C_MAX_PENDING];
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) seq[i] = begin_cancel_request();
    TB_CHECK_EQ_U(command("I2C_RECV 1 68 1 4000000000 6", TB_ENOSPC), 0);
    cancel_request(seq[0], TB_OK);
    uint32_t ninth = begin_cancel_request();
    TB_CHECK_EQ_U(ninth, seq[TB_I2C_MAX_PENDING - 1u] + 1u);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                                .seq = i == 0u ? ninth : seq[i],
                                .payload.i2c_resp = {.status = TB_I2C_NAK}};
        send_frame(&frame);
        i2c_result(frame.seq, &frame.payload.i2c_resp);
    }
    tb_link_frame_t frame = sync_request(908);
    send_frame(&frame);
    sync_reply(908);
    cancel_finish();
}
static void i2c_test(void) {
    uint32_t first = handshake(false);
    uint32_t seq[3];
    seq[0] = (uint32_t)command("I2C_SEND 1 68 1 4000000000 24aF", TB_OK);
    seq[1] = (uint32_t)command("I2C_RECV 1 35 1 4000000000 2", TB_OK);
    char line[TB_HOSTSIM_LINE_CAPACITY];
    const char *prefix = "I2C_SENDRECV 255 127 0 4000000000 512 ";
    size_t size = strlen(prefix);
    memcpy(line, prefix, size);
    for (size_t i = 0; i < TB_I2C_MAX_DATA; ++i)
        (void)snprintf(line + size + 2u * i, 3, "%02x", (unsigned)(uint8_t)i);
    seq[2] = (uint32_t)command(line, TB_OK);
    tb_link_frame_t requests[3];
    for (size_t i = 0; i < 3; ++i) {
        requests[i] = read_frame();
        TB_CHECK_EQ_U(requests[i].type, TB_LINK_I2C_XFER_REQ);
        TB_CHECK_EQ_U(requests[i].seq, seq[i]);
        TB_CHECK_EQ_U(seq[i], first + TB_GPIO_COUNT + 1u + i);
    }
    TB_CHECK_EQ_U(requests[0].payload.i2c_req.write_len, 2);
    TB_CHECK_EQ_U(requests[0].payload.i2c_req.read_len, 0);
    TB_CHECK_EQ_U(requests[0].payload.i2c_req.data[0], 0x24);
    TB_CHECK_EQ_U(requests[0].payload.i2c_req.data[1], 0xaf);
    TB_CHECK_EQ_U(requests[1].payload.i2c_req.address, 35);
    TB_CHECK_EQ_U(requests[1].payload.i2c_req.write_len, 0);
    TB_CHECK_EQ_U(requests[1].payload.i2c_req.read_len, 2);
    TB_CHECK_EQ_U(requests[2].payload.i2c_req.bus, 255);
    TB_CHECK_EQ_U(requests[2].payload.i2c_req.address, 127);
    TB_CHECK_EQ_U(requests[2].payload.i2c_req.stop, 0);
    TB_CHECK_EQ_U(requests[2].payload.i2c_req.write_len, 512);
    TB_CHECK_EQ_U(requests[2].payload.i2c_req.read_len, 512);
    for (size_t i = 0; i < TB_I2C_MAX_DATA; ++i)
        TB_CHECK_EQ_U(requests[2].payload.i2c_req.data[i], (uint8_t)i);
    for (size_t i = 3; i-- > 0;) {
        tb_link_frame_t response = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                                    .seq = seq[i], .t_ns = UINT64_MAX};
        response.payload.i2c_resp.read_len = requests[i].payload.i2c_req.read_len;
        memcpy(response.payload.i2c_resp.data, requests[2].payload.i2c_req.data,
               response.payload.i2c_resp.read_len);
        send_frame(&response);
        i2c_result(seq[i], &response.payload.i2c_resp);
    }
    for (uint8_t status = TB_I2C_NAK; status <= TB_I2C_TIMEOUT; ++status) {
        uint32_t seq_value = (uint32_t)command("I2C_RECV 1 68 1 4000000000 6", TB_OK);
        tb_link_frame_t frame = read_frame();
        TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
        frame.type = TB_LINK_I2C_XFER_RESP;
        frame.payload.i2c_resp = (tb_i2c_response_t){.status = status};
        send_frame(&frame);
        i2c_result(seq_value, &frame.payload.i2c_resp);
    }
    uint32_t timed = (uint32_t)command("I2C_RECV 1 68 1 100000000 6", TB_OK);
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    uint64_t started = frame.t_ns;
    frame = read_frame(); /* No response: poll must wake for the core deadline. */
    TB_CHECK_EQ_U(frame.type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(frame.payload.notice.kind, TB_NOTICE_I2C_TIMEOUT);
    TB_CHECK_EQ_U(frame.payload.notice.pin, TB_NOTICE_NO_PIN);
    TB_CHECK_EQ_U(frame.payload.notice.level, 0);
    TB_CHECK_EQ_U(frame.payload.notice.related_seq, timed);
    TB_CHECK(frame.t_ns >= started + UINT64_C(100000000));
    tb_i2c_response_t timeout = {.status = TB_I2C_TIMEOUT};
    i2c_result(timed, &timeout);
    frame.type = TB_LINK_I2C_XFER_RESP;
    frame.seq = timed;
    frame.payload.i2c_resp = (tb_i2c_response_t){.status = TB_I2C_OK, .read_len = 6};
    send_frame(&frame);
    frame = sync_request(900);
    send_frame(&frame);
    sync_reply(900);
    quit();
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=4") != NULL);
}
static void i2c_shutdown_test(bool reconnect, bool quitting) {
    uint32_t first = handshake(false);
    uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 4000000000 6", TB_OK);
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    if (quitting) (void)command("QUIT", TB_OK);
    else { close(child.peer); child.peer = -1; }
    i2c_abandoned(seq);
    if (reconnect) {
        accept_peer();
        TB_CHECK_EQ_U(handshake(false), first + TB_GPIO_COUNT + 2u);
        frame.type = TB_LINK_I2C_XFER_RESP;
        frame.payload.i2c_resp = (tb_i2c_response_t){.status = TB_I2C_OK, .read_len = 6};
        send_frame(&frame);
        frame = sync_request(901);
        send_frame(&frame);
        sync_reply(901);
        quit();
        TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=4") != NULL);
    } else finish(quitting ? 0 : 74);
    stdout_eof();
    if (quitting) TB_CHECK(strstr(child.errors, "EXIT code=0 dropped=0 verdict=INCONCLUSIVE") != NULL);
}
static void i2c_read_len_test(void) {
    (void)handshake(false);
    uint32_t seq = (uint32_t)command("I2C_RECV 1 68 1 4000000000 6", TB_OK);
    tb_link_frame_t frame = read_frame();
    TB_CHECK_EQ_U(frame.type, TB_LINK_I2C_XFER_REQ);
    frame.type = TB_LINK_I2C_XFER_RESP;
    frame.payload.i2c_resp = (tb_i2c_response_t){.status = TB_I2C_OK, .read_len = 5};
    send_frame(&frame);
    i2c_abandoned(seq);
    finish(76);
    stdout_eof();
    TB_CHECK(strstr(child.errors, "RECEIVE_STATUS code=7 type=6") != NULL);
    TB_CHECK(strstr(child.errors, "LINK_DISCONNECTED code=76 verdict=INCONCLUSIVE") != NULL);
}
static void i2c_tx_overflow_test(void) {
    uint32_t first = handshake(false);
    TB_CHECK_EQ_U(command("I2C_SEND 1 68 1 4000000000 24af", TB_EIO), 0);
    finish(74);
    stdout_eof();
    const char *failure = strstr(child.errors, "TB_LINK_TX_OVERFLOW ");
    REQUIRE(failure != NULL);
    uint32_t dropped = 0, rejected = 0;
    REQUIRE(sscanf(failure, "TB_LINK_TX_OVERFLOW dropped=%" SCNu32 " first_seq=%" SCNu32,
                   &dropped, &rejected) == 2);
    TB_CHECK_EQ_U(dropped, 1);
    TB_CHECK_EQ_U(rejected, first + TB_GPIO_COUNT + 1u);
    old_session_prefix(rejected, first, rejected);
    TB_CHECK(strstr(child.errors, "LINK_DISCONNECTED code=74 verdict=INCONCLUSIVE") != NULL);
}
static void stdin_null_test(void) {
    (void)handshake(false);
    tb_link_frame_t frame = sync_request(902);
    send_frame(&frame);
    sync_reply(902);
    frame = input(903, TB_INPUT_HIGH, 0);
    send_frame(&frame);
    notice(903, TB_INPUT_HIGH, 0);
    frame = sync_request(904);
    send_frame(&frame);
    sync_reply(904);
    REQUIRE(kill(child.pid, SIGTERM) == 0);
    finish(143);
    stdout_eof();
    TB_CHECK(strstr(child.errors, "LOCAL_IO_ERROR") == NULL);
}
int main(int argc, char **argv) {
    REQUIRE(argc == 3);
    REQUIRE(atexit(cleanup) == 0);
    REQUIRE(pipe(child_wake) == 0);
    set_flags(child_wake[0], true); set_flags(child_wake[1], true);
    struct sigaction action = {0};
    action.sa_handler = child_signal; sigemptyset(&action.sa_mask);
    REQUIRE(sigaction(SIGCHLD, &action, NULL) == 0);
    action.sa_handler = SIG_IGN;
    REQUIRE(sigaction(SIGPIPE, &action, NULL) == 0);
    bool retry = strcmp(argv[2], "connect_retry") == 0;
    bool reconnect = strcmp(argv[2], "reconnect") == 0 || strcmp(argv[2], "reconnect_timeout") == 0 ||
                     strcmp(argv[2], "tx_overflow_reconnect") == 0 ||
                     strcmp(argv[2], "frame_timeout_reconnect") == 0 ||
                     strcmp(argv[2], "i2c_reconnect") == 0 || retry;
    bool setup_error = strcmp(argv[2], "setup_error") == 0;
    bool timed = strcmp(argv[2], "timeout") == 0 || strcmp(argv[2], "reconnect_timeout") == 0 || retry;
    start(argv[1], reconnect, timed ? "500" : "3000", argv[2]);
    if (retry || setup_error) {
        if (retry) {
            for (size_t i = 0; i < 3u; ++i) {
                accept_peer();
                close(child.peer); child.peer = -1;
            }
            close(child.listener); child.listener = -1;
        }
        finish(retry ? 69 : 74);
        if (retry) {
            retry_log();
            TB_CHECK_EQ_U(occurrences(child.errors, "LINK_DISCONNECTED "), 0);
        }
        return tb_test_result();
    }
    accept_peer();
    if (strcmp(argv[2], "led_button") == 0) led_button();
    else if (strcmp(argv[2], "fault_stuck") == 0) fault_stuck_test();
    else if (strcmp(argv[2], "fault_nak") == 0) fault_nak_test();
    else if (strcmp(argv[2], "fault_disconnect") == 0) fault_disconnect_test();
    else if (strcmp(argv[2], "fault_deferred") == 0) fault_deferred_test();
    else if (strcmp(argv[2], "i2c") == 0) i2c_test();
    else if (strcmp(argv[2], "i2c_cancel") == 0) i2c_cancel_test();
    else if (strcmp(argv[2], "i2c_cancel_unknown") == 0) i2c_cancel_unknown_test();
    else if (strcmp(argv[2], "i2c_cancel_late") == 0) i2c_cancel_late_test();
    else if (strcmp(argv[2], "i2c_cancel_slot_free") == 0) i2c_cancel_slot_free_test();
    else if (strcmp(argv[2], "i2c_read_len") == 0) i2c_read_len_test();
    else if (strcmp(argv[2], "i2c_tx_overflow") == 0) i2c_tx_overflow_test();
    else if (strcmp(argv[2], "stdin_null") == 0) stdin_null_test();
    else if (strcmp(argv[2], "i2c_reconnect") == 0 || strcmp(argv[2], "i2c_disconnect") == 0 ||
             strcmp(argv[2], "i2c_quit") == 0)
        i2c_shutdown_test(reconnect, strcmp(argv[2], "i2c_quit") == 0);
    else if (strcmp(argv[2], "late_inputs") == 0) late_inputs_test();
    else if (strcmp(argv[2], "late_sync") == 0) late_sync_test();
    else if (strcmp(argv[2], "reconnect") == 0) reconnect_test();
    else if (strcmp(argv[2], "deferred") == 0) deferred_test();
    else if (strcmp(argv[2], "recoverable") == 0) recoverable_test();
    else if (strcmp(argv[2], "version") == 0) version_test();
    else if (strcmp(argv[2], "framing") == 0) framing_test();
    else if (strcmp(argv[2], "commands") == 0) commands_test();
    else if (strcmp(argv[2], "tx_overflow") == 0 || strcmp(argv[2], "tx_overflow_reconnect") == 0)
        tx_overflow_test(reconnect);
    else if (strcmp(argv[2], "frame_timeout") == 0 || strcmp(argv[2], "frame_timeout_reconnect") == 0 ||
             strcmp(argv[2], "frame_payload_timeout") == 0 || strcmp(argv[2], "frame_prehello_timeout") == 0)
        frame_timeout_test(reconnect, strcmp(argv[2], "frame_payload_timeout") == 0,
                           strcmp(argv[2], "frame_prehello_timeout") == 0);
    else if (strcmp(argv[2], "frame_idle") == 0) frame_idle_test();
    else if (strcmp(argv[2], "timeout") == 0) { finish(69); TB_CHECK(strstr(child.errors, "CONNECT_TIMEOUT") != NULL); }
    else if (strcmp(argv[2], "prehello") == 0) {
        tb_link_frame_t frame = input(1, 1, UINT64_MAX); send_frame(&frame); finish(76);
    } else {
        (void)handshake(false);
        if (strcmp(argv[2], "flags_nonblock") == 0) quit();
        else if (strcmp(argv[2], "sigint") == 0) { REQUIRE(kill(child.pid, SIGINT) == 0); finish(130); }
        else if (strcmp(argv[2], "sigterm") == 0) { REQUIRE(kill(child.pid, SIGTERM) == 0); finish(143); }
        else if (strcmp(argv[2], "disconnect") == 0) {
            close(child.peer); child.peer = -1; finish(74);
            TB_CHECK(strstr(child.errors, "verdict=INCONCLUSIVE") != NULL);
        } else if (strcmp(argv[2], "output_closed") == 0) {
            close(child.output); child.output = -1;
            write_all(child.input, "NOW\n", 4);
            finish(74);
            TB_CHECK(strstr(child.errors, "LOCAL_IO_ERROR") != NULL);
        } else if (strcmp(argv[2], "reconnect_timeout") == 0) {
            close(child.peer); child.peer = -1;
            close(child.listener); child.listener = -1;
            finish(69);
            retry_log();
            TB_CHECK_EQ_U(occurrences(child.errors, "LINK_DISCONNECTED "), 1);
        } else REQUIRE(false);
    }
    return tb_test_result();
}
