#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/neutrino.h>
#include <sys/rpi_gpio.h>
#include <time.h>
#include <unistd.h>

static unsigned checks, failures;

static void check(bool passed, const char *name) {
    ++checks;
    if (!passed) {
        ++failures;
    }
    printf("%s %u - %s\n", passed ? "ok" : "not ok", checks, name);
}

static long send_message(int fd, void *msg, size_t size) {
    uint64_t timeout = UINT64_C(2000000000);
    if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL,
                     &timeout, NULL) == -1) {
        return -1;
    }
    return MsgSend(fd, msg, size, msg, size);
}

static void expect(int fd, void *msg, size_t size, int expected, const char *name) {
    errno = 0;
    long result = send_message(fd, msg, size);
    int error = errno;
    bool passed = expected == 0 ? result == 0 : result == -1 && error == expected;
    if (!passed) {
        printf("# result=%ld errno=%d expected=%d\n", result, error, expected);
    }
    check(passed, name);
}

static rpi_gpio_msg_t command(unsigned subtype, unsigned pin, unsigned value) {
    rpi_gpio_msg_t msg = {0};
    msg.hdr.type = _IO_MSG;
    msg.hdr.mgrid = RPI_GPIO_IOMGR;
    msg.hdr.subtype = (uint16_t)subtype;
    msg.gpio = pin;
    msg.value = value;
    return msg;
}

static rpi_gpio_event_t registration(unsigned pin, const struct sigevent *event) {
    rpi_gpio_event_t msg = {0};
    msg.hdr.type = _IO_MSG;
    msg.hdr.mgrid = RPI_GPIO_IOMGR;
    msg.hdr.subtype = RPI_GPIO_ADD_EVENT;
    msg.gpio = pin;
    msg.detect = RPI_EVENT_EDGE_RISING | RPI_EVENT_EDGE_FALLING;
    msg.event = *event;
    return msg;
}

int main(void) {
    puts("TAP version 13");
    int fd = open("/dev/gpio/msg", O_RDWR);
    if (fd == -1) {
        perror("open /dev/gpio/msg");
        return 1;
    }
    const char *missing_paths[] = {"/dev/gpio/99", "/dev/gpio/msg/x"};
    for (size_t i = 0; i < sizeof(missing_paths) / sizeof(missing_paths[0]); ++i) {
        errno = 0;
        int missing = open(missing_paths[i], O_RDONLY);
        check(missing == -1 && errno == ENOENT, "unknown path open returns ENOENT");
        if (missing != -1) {
            (void)close(missing);
        }
    }
    int directory = open("/dev/gpio", O_RDONLY);
    check(directory != -1, "open GPIO directory");
    if (directory != -1) {
        io_read_t request = {0};
        request.i.type = _IO_READ;
        request.i.nbytes = 1;
        expect(directory, &request, sizeof(request.i) - 1u, EBADMSG,
               "short _IO_READ is rejected with EBADMSG");
        (void)close(directory);
    }
    rpi_gpio_msg_t msg = command(UINT16_MAX, 0, 0);
    expect(fd, &msg, sizeof(msg), ENOSYS, "unknown subtype replies");
    msg = command(RPI_GPIO_READ, 0, 0);
    msg.hdr.mgrid = 0;
    expect(fd, &msg, sizeof(msg), ENOSYS, "wrong mgrid replies");
    msg = command(RPI_GPIO_READ, 0, 0);
    expect(fd, &msg, sizeof(msg.hdr), EINVAL, "short message replies");
    expect(fd, &msg, sizeof(msg) - 1u, EINVAL, "truncated value replies");
    unsigned invalid_pins[] = {28u, 256u, UINT_MAX};
    for (size_t i = 0; i < sizeof(invalid_pins) / sizeof(invalid_pins[0]); ++i) {
        msg = command(RPI_GPIO_PWM_DUTY, invalid_pins[i], 25);
        expect(fd, &msg, sizeof(msg), EINVAL, "native pin checked before narrowing");
    }
    unsigned invalid_duties[] = {1025u, 65561u, UINT_MAX};
    for (size_t i = 0; i < sizeof(invalid_duties) / sizeof(invalid_duties[0]); ++i) {
        msg = command(RPI_GPIO_PWM_DUTY, 0, invalid_duties[i]);
        expect(fd, &msg, sizeof(msg), EINVAL, "native duty checked before narrowing");
    }
    msg = command(RPI_GPIO_WRITE, 0, 256);
    expect(fd, &msg, sizeof(msg), EINVAL, "native level checked before narrowing");
    msg = command(RPI_GPIO_SET_SELECT, 0, 256);
    expect(fd, &msg, sizeof(msg), EINVAL, "native select checked before narrowing");
    msg = command(RPI_GPIO_PUD, 0, 256);
    expect(fd, &msg, sizeof(msg), EINVAL, "native pull checked before narrowing");

    rpi_gpio_pwm_t pwm = {0};
    pwm.hdr.type = _IO_MSG;
    pwm.hdr.subtype = RPI_GPIO_PWM_SETUP;
    pwm.hdr.mgrid = RPI_GPIO_IOMGR;
    pwm.frequency = 50;
    pwm.range = 65536u + 1024u;
    pwm.mode = RPI_PWM_MODE_MS;
    expect(fd, &pwm, sizeof(pwm), EINVAL, "native PWM range checked before narrowing");
    pwm.range = 1024;
    pwm.mode = 256;
    expect(fd, &pwm, sizeof(pwm), EINVAL, "native PWM mode checked before narrowing");
    pwm.mode = RPI_PWM_MODE_MS;
    pwm.frequency = 0;
    expect(fd, &pwm, sizeof(pwm), EINVAL, "zero PWM frequency rejected");
    expect(fd, &pwm, sizeof(pwm) - 1u, EINVAL, "short PWM message replies");

    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int coid = chid == -1 ? -1 : ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) {
        perror("event channel");
        (void)close(fd);
        return 1;
    }
    struct sigevent event;
    SIGEV_PULSE_INIT(&event, coid, -1, _PULSE_CODE_MINAVAIL, 42);
    check(MsgRegisterEvent(&event, fd) == 0, "register secure event");
    rpi_gpio_event_t add = registration(6, &event);
    expect(fd, &add, sizeof(add) - 1u, EINVAL, "short event message replies");
    unsigned invalid_detect[] = {0u, RPI_EVENT_LEVEL_HIGH, RPI_EVENT_LEVEL_LOW,
                                RPI_EVENT_EDGE_RISING | RPI_EVENT_LEVEL_HIGH, 256u, UINT_MAX};
    for (size_t i = 0; i < sizeof(invalid_detect) / sizeof(invalid_detect[0]); ++i) {
        add.detect = invalid_detect[i];
        expect(fd, &add, sizeof(add), EINVAL, "level or invalid detect bits rejected");
    }
    add = registration(256, &event);
    expect(fd, &add, sizeof(add), EINVAL, "event pin checked before narrowing");
    add = registration(6, &event);
    memset(&add.event, 0, sizeof(add.event));
    add.event.sigev_notify = INT_MAX;
    expect(fd, &add, sizeof(add), EINVAL, "invalid sigevent notify type is rejected with EINVAL");
    int closed_coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    check(closed_coid != -1, "create pulse connection for MsgVerifyEvent test");
    if (closed_coid != -1) {
        check(ConnectDetach(closed_coid) == 0, "close pulse connection before ADD_EVENT");
        struct sigevent invalid;
        SIGEV_PULSE_INIT(&invalid, closed_coid, -1, _PULSE_CODE_MINAVAIL, 42);
        add = registration(6, &invalid);
        expect(fd, &add, sizeof(add), EINVAL, "MsgVerifyEvent rejects pulse on closed coid with EINVAL");
    }
    msg = command(RPI_GPIO_SET_SELECT, 6, RPI_GPIO_FUNC_IN);
    expect(fd, &msg, sizeof(msg), 0, "configure input");
    msg = command(RPI_GPIO_PUD, 6, RPI_GPIO_PUD_DOWN);
    expect(fd, &msg, sizeof(msg), 0, "initial input low");
    add = registration(6, &event);
    expect(fd, &add, sizeof(add), 0, "registered pulse ADD_EVENT succeeds with EOK");
    expect(fd, &add, sizeof(add), EBUSY, "duplicate ADD_EVENT replies EBUSY");
    msg = command(RPI_GPIO_PUD, 6, RPI_GPIO_PUD_UP);
    expect(fd, &msg, sizeof(msg), 0, "pull edge delivers registered event");
    struct _pulse pulse;
    uint64_t timeout = UINT64_C(2000000000);
    int armed = TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_RECEIVE, NULL, &timeout, NULL);
    int received = armed == -1 ? -1 : MsgReceivePulse(chid, &pulse, sizeof(pulse), NULL);
    check(received == 0 && pulse.code == _PULSE_CODE_MINAVAIL && pulse.value.sival_int == 42,
          "pulse retains registered client event_id 42");
    add = registration(7, &event);
    expect(fd, &add, sizeof(add), 0, "second subscription for same owner");
    check(MsgUnregisterEvent(&event) == 0, "unregister event to force delivery failure");
    msg = command(RPI_GPIO_PUD, 6, RPI_GPIO_PUD_DOWN);
    expect(fd, &msg, sizeof(msg), 0, "delivery failure does not fail GPIO command");
    int other = open("/dev/gpio/msg", O_RDWR);
    check(other != -1, "open another owner");
    if (other != -1) {
        SIGEV_PULSE_INIT(&event, coid, -1, _PULSE_CODE_MINAVAIL, 43);
        check(MsgRegisterEvent(&event, other) == 0, "register event for new owner");
        add = registration(7, &event);
        expect(other, &add, sizeof(add), 0, "failed delivery removed all owner subscriptions");
        check(close(other) == 0, "close OCB with subscription");
        SIGEV_PULSE_INIT(&event, coid, -1, _PULSE_CODE_MINAVAIL, 44);
        check(MsgRegisterEvent(&event, fd) == 0, "register replacement event for original owner");
        add = registration(7, &event);
        expect(fd, &add, sizeof(add), 0, "closed OCB releases pin registration");
    }
    check(close(fd) == 0, "close test client");
    (void)ConnectDetach(coid);
    (void)ChannelDestroy(chid);
    printf("1..%u\n", checks);
    return failures == 0 ? 0 : 1;
}
