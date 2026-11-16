#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/neutrino.h>
#include <sys/rpi_gpio.h>
#include <time.h>
#include <unistd.h>

static long send_message(int fd, void *message, size_t size) {
    uint64_t timeout = UINT64_C(2000000000);
    if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY,
                     NULL, &timeout, NULL) == -1) return -1;
    return MsgSend(fd, message, size, message, size);
}

static bool gpio(int fd, uint16_t subtype, unsigned value, unsigned expected) {
    rpi_gpio_msg_t message = {0};
    message.hdr.type = _IO_MSG;
    message.hdr.mgrid = RPI_GPIO_IOMGR;
    message.hdr.subtype = subtype;
    message.gpio = 18;
    message.value = value;
    long result = send_message(fd, &message, sizeof(message));
    if (result != 0 || (subtype == RPI_GPIO_READ && message.value != expected)) {
        fprintf(stderr, "GPIO subtype=%u reply=%ld value=%u expected=%u errno=%d\n",
                subtype, result, message.value, expected, errno);
        return false;
    }
    return true;
}

static bool pulse(int channel) {
    uint64_t timeout = UINT64_C(10000000000);
    struct _pulse message = {0};
    if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_RECEIVE, NULL, &timeout, NULL) == -1 ||
        MsgReceivePulse(channel, &message, sizeof(message), NULL) == -1) {
        perror("wait for GPIO edge");
        return false;
    }
    if (message.code != _PULSE_CODE_MINAVAIL || message.value.sival_int != 77) {
        fputs("Unexpected GPIO pulse\n", stderr);
        return false;
    }
    return true;
}

int main(void) {
    int fd = open("/dev/gpio/msg", O_RDWR);
    int channel = -1, connection = -1, result = 1;
    if (fd == -1) {
        perror("open /dev/gpio/msg");
        return result;
    }
    if (!gpio(fd, RPI_GPIO_SET_SELECT, RPI_GPIO_FUNC_IN, 0) ||
        !gpio(fd, RPI_GPIO_PUD, RPI_GPIO_PUD_UP, 0)) goto done;
    channel = ChannelCreate(0);
    if (channel == -1) goto done;
    connection = ConnectAttach(0, 0, channel, _NTO_SIDE_CHANNEL, 0);
    if (connection == -1) goto done;
    struct sigevent event;
    SIGEV_PULSE_INIT(&event, connection, -1, _PULSE_CODE_MINAVAIL, 77);
    if (MsgRegisterEvent(&event, fd) == -1) goto done;
    rpi_gpio_event_t registration = {0};
    registration.hdr.type = _IO_MSG;
    registration.hdr.mgrid = RPI_GPIO_IOMGR;
    registration.hdr.subtype = RPI_GPIO_ADD_EVENT;
    registration.gpio = 18;
    registration.detect = RPI_EVENT_EDGE_RISING | RPI_EVENT_EDGE_FALLING;
    registration.event = event;
    if (send_message(fd, &registration, sizeof(registration)) != 0) goto done;
    puts("READY: GPIO18 pull-up and both-edge subscription");
    (void)fflush(stdout);
    if (!pulse(channel) || !gpio(fd, RPI_GPIO_READ, 0, 0)) goto done;
    puts("LOW: host input drive observed");
    (void)fflush(stdout);
    if (!pulse(channel) || !gpio(fd, RPI_GPIO_READ, 0, 1)) goto done;
    result = 0;
done:
    if (close(fd) == -1) result = 1;
    if (connection != -1 && ConnectDetach(connection) == -1) result = 1;
    if (channel != -1 && ChannelDestroy(channel) == -1) result = 1;
    if (result == 0) puts("PASS: session reset released GPIO18 to pull-up; GPIO client remained responsive");
    else fprintf(stderr, "GPIO frame-timeout client failed errno=%d\n", errno);
    return result;
}
