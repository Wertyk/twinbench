#include "../../qnx/i2c_rpc.h"

#include <errno.h>
#include <fcntl.h>
#include <hw/i2c.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/neutrino.h>
#include <sys/rpi_gpio.h>
#include <time.h>
#include <unistd.h>

/* TCG observation bound, deliberately below the daemon's 2-second deadline. */
#define FAULT_REPLY_BOUND_NS UINT64_C(1500000000)
_Static_assert(FAULT_REPLY_BOUND_NS < TB_I2C_TIMEOUT_NS, "fault test must distinguish deadline completion");

static unsigned checks, failures;

static void check(bool passed, const char *name) {
    ++checks;
    failures += passed ? 0u : 1u;
    printf("%s %u - %s\n", passed ? "ok" : "not ok", checks, name);
    (void)fflush(stdout);
}

static uint64_t now_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) == -1) {
        perror("CLOCK_MONOTONIC");
        exit(2);
    }
    return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
}

static bool arm(uint64_t timeout, uint32_t flags) {
    return TimerTimeout(CLOCK_MONOTONIC, flags, NULL, &timeout, NULL) == 0;
}

static long gpio(int fd, unsigned subtype, unsigned pin, unsigned value) {
    rpi_gpio_msg_t msg = {0};
    msg.hdr.type = _IO_MSG;
    msg.hdr.mgrid = RPI_GPIO_IOMGR;
    msg.hdr.subtype = (uint16_t)subtype;
    msg.gpio = pin;
    msg.value = value;
    if (!arm(TB_I2C_SEND_TIMEOUT_NS, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY) ||
        MsgSend(fd, &msg, sizeof(msg), &msg, sizeof(msg)) == -1) {
        return -1;
    }
    return subtype == RPI_GPIO_READ ? (long)msg.value : 0;
}

static void output(const char *mode) {
    int fd = open("/dev/gpio/msg", O_RDWR);
    check(fd != -1, "open GPIO message endpoint");
    if (fd == -1) {
        return;
    }
    if (strcmp(mode, "output-baseline") == 0) {
        check(gpio(fd, RPI_GPIO_SET_SELECT, 16, RPI_GPIO_FUNC_OUT) == 0, "select GPIO16 output");
        check(gpio(fd, RPI_GPIO_WRITE, 16, 0) == 0, "baseline writes GPIO16 LOW");
        check(gpio(fd, RPI_GPIO_READ, 16, 0) == 0, "baseline client reads LOW");
    } else if (strcmp(mode, "output-stuck") == 0) {
        const unsigned levels[] = {1, 1, 0};
        for (size_t i = 0; i < sizeof(levels) / sizeof(levels[0]); ++i) {
            check(gpio(fd, RPI_GPIO_WRITE, 16, levels[i]) == 0, "WRITE under STUCK_HIGH succeeds");
            check(gpio(fd, RPI_GPIO_READ, 16, 0) == 1, "client READ stays HIGH for writes HIGH, HIGH, LOW");
        }
    } else if (strcmp(mode, "output-clear") == 0) {
        check(gpio(fd, RPI_GPIO_READ, 16, 0) == 0, "CLEAR returns client READ to pre-fault LOW");
    } else if (strcmp(mode, "output-latch-write") == 0) {
        check(gpio(fd, RPI_GPIO_READ, 16, 0) == 0, "STUCK_LOW equals pre-fault LOW");
        check(gpio(fd, RPI_GPIO_WRITE, 16, 1) == 0, "write opposite HIGH latch under STUCK_LOW");
        check(gpio(fd, RPI_GPIO_READ, 16, 0) == 0, "STUCK_LOW masks the new HIGH latch");
    } else if (strcmp(mode, "output-latch-clear") == 0) {
        check(gpio(fd, RPI_GPIO_READ, 16, 0) == 1,
              "CLEAR reveals HIGH written under STUCK_LOW, opposite to pre-fault LOW");
    }
    check(close(fd) == 0, "close GPIO client");
}

static bool pulse(int chid) {
    struct _pulse value = {0};
    bool received = arm(UINT64_C(15000000000), _NTO_TIMEOUT_RECEIVE) &&
        MsgReceivePulse(chid, &value, sizeof(value), NULL) == 0;
    return received && value.code == _PULSE_CODE_MINAVAIL && value.value.sival_int == 42;
}

static void input(void) {
    int fd = open("/dev/gpio/msg", O_RDWR);
    check(fd != -1, "open GPIO event endpoint");
    if (fd == -1) {
        return;
    }
    check(gpio(fd, RPI_GPIO_SET_SELECT, 20, RPI_GPIO_FUNC_IN) == 0, "select GPIO20 input");
    check(gpio(fd, RPI_GPIO_PUD, 20, RPI_GPIO_PUD_UP) == 0, "pull GPIO20 HIGH before FAULT");
    check(gpio(fd, RPI_GPIO_READ, 20, 0) == 1, "baseline input READ is HIGH");
    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int coid = chid == -1 ? -1 : ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    check(coid != -1, "create secure pulse endpoint");
    if (coid != -1) {
        struct sigevent event;
        SIGEV_PULSE_INIT(&event, coid, -1, _PULSE_CODE_MINAVAIL, 42);
        check(MsgRegisterEvent(&event, fd) == 0, "register client event_id 42");
        rpi_gpio_event_t msg = {0};
        msg.hdr.type = _IO_MSG;
        msg.hdr.mgrid = RPI_GPIO_IOMGR;
        msg.hdr.subtype = RPI_GPIO_ADD_EVENT;
        msg.gpio = 20;
        msg.detect = RPI_EVENT_EDGE_RISING | RPI_EVENT_EDGE_FALLING;
        msg.event = event;
        check(arm(TB_I2C_SEND_TIMEOUT_NS, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY) &&
              MsgSend(fd, &msg, sizeof(msg), NULL, 0) == 0, "subscribe both INPUT edges");
        puts("# READY: GPIO20 subscription installed");
        (void)fflush(stdout);
        check(pulse(chid), "FAULT falling edge delivers registered event_id 42");
        check(gpio(fd, RPI_GPIO_READ, 20, 0) == 0, "input client READ sees STUCK_LOW");
        puts("# STUCK: GPIO20 client observed LOW");
        (void)fflush(stdout);
        check(pulse(chid), "CLEAR rising edge delivers registered event_id 42");
        check(gpio(fd, RPI_GPIO_READ, 20, 0) == 1, "client READ is HIGH after CLEAR rising edge");
        check(close(fd) == 0, "close subscribed GPIO client");
        (void)ConnectDetach(coid);
    } else {
        (void)close(fd);
    }
    if (chid != -1) {
        (void)ChannelDestroy(chid);
    }
}

static void retained_input(bool baseline) {
    int fd = open("/dev/gpio/msg", O_RDWR);
    check(fd != -1, "open GPIO retained-input endpoint");
    if (fd == -1) {
        return;
    }
    if (baseline) {
        check(gpio(fd, RPI_GPIO_SET_SELECT, 20, RPI_GPIO_FUNC_IN) == 0, "select retained-input GPIO20");
        check(gpio(fd, RPI_GPIO_PUD, 20, RPI_GPIO_PUD_UP) == 0, "retained-input baseline uses pull-UP");
        check(gpio(fd, RPI_GPIO_READ, 20, 0) == 1, "pre-fault input READ is HIGH from pull-UP");
    } else {
        check(gpio(fd, RPI_GPIO_READ, 20, 0) == 0,
              "CLEAR applies retained LOW to client READ, opposite to pull-UP and previous HIGH");
    }
    check(close(fd) == 0, "close retained-input client");
}

static void i2c(bool expect_error, bool disconnect) {
    int fd = open("/dev/i2c1", O_RDWR);
    check(fd != -1, "open /dev/i2c1");
    if (fd == -1) {
        return;
    }
    struct { i2c_recv_t header; uint8_t data[1]; } msg = {
        .header = {.slave = {0x44, I2C_ADDRFMT_7BIT}, .len = 1, .stop = 1}};
    uint64_t start = now_ns();
    bool armed = arm(TB_I2C_SEND_TIMEOUT_NS, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY);
    int result = armed ? devctl(fd, DCMD_I2C_RECV, &msg, sizeof(msg), NULL) : EINVAL;
    uint64_t end = now_ns();
    printf("# I2C start_ns=%llu end_ns=%llu elapsed_ns=%llu bound_ns=%llu core_deadline_ns=%llu status=%d\n",
        (unsigned long long)start, (unsigned long long)end, (unsigned long long)(end - start),
        (unsigned long long)FAULT_REPLY_BOUND_NS, (unsigned long long)TB_I2C_TIMEOUT_NS, result);
    check(armed, "arm client IPC deadline");
    if (expect_error) {
        check(result != EOK, "I2C transfer returns an error to /dev/i2c1 client");
        check(end - start < FAULT_REPLY_BOUND_NS, disconnect
              ? "DISCONNECT total client blocking below 1.5 seconds excludes core deadline completion"
              : "NAK total client blocking below 1.5 seconds excludes core deadline completion");
        i2c_status_t status = 0;
        check(devctl(fd, DCMD_I2C_STATUS, &status, sizeof(status), NULL) == EOK &&
              (status & I2C_STATUS_NACK) != 0, "driver reports I2C_STATUS_NACK after failed transfer");
    } else {
        check(result == EOK && msg.data[0] == 0x44, "baseline host response reaches /dev/i2c1 client");
    }
    check(close(fd) == 0, "close I2C client");
}

int main(int argc, char **argv) {
    if (argc != 2) {
        return 2;
    }
    puts("TAP version 13");
    if (strncmp(argv[1], "output-", 7) == 0) {
        output(argv[1]);
    } else if (strcmp(argv[1], "input") == 0) {
        input();
    } else if (strcmp(argv[1], "input-retained-low") == 0 || strcmp(argv[1], "input-baseline") == 0) {
        retained_input(strcmp(argv[1], "input-baseline") == 0);
    } else if (strcmp(argv[1], "i2c-ok") == 0 || strcmp(argv[1], "i2c-error") == 0 ||
               strcmp(argv[1], "i2c-disconnect") == 0) {
        i2c(strcmp(argv[1], "i2c-ok") != 0, strcmp(argv[1], "i2c-disconnect") == 0);
    } else {
        return 2;
    }
    printf("1..%u\n", checks);
    return failures == 0 ? 0 : 1;
}
