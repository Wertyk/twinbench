#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/neutrino.h>
#include <sys/rpi_gpio.h>
#include <time.h>
#include <unistd.h>

static int send_checked(int fd, void *message, size_t size) {
    uint64_t timeout = UINT64_C(2000000000);
    if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY,
                     NULL, &timeout, NULL) == -1 || MsgSend(fd, message, size, message, size) == -1) {
        perror("GPIO command");
        return -1;
    }
    return 0;
}

static int gpio(int fd, uint16_t subtype, unsigned pin, unsigned value) {
    rpi_gpio_msg_t message = {0};
    message.hdr.type = _IO_MSG;
    message.hdr.mgrid = RPI_GPIO_IOMGR;
    message.hdr.subtype = subtype;
    message.gpio = pin;
    message.value = value;
    return send_checked(fd, &message, sizeof(message));
}

int main(void) {
    int fd = open("/dev/gpio/msg", O_RDWR);
    if (fd == -1) {
        perror("open /dev/gpio/msg");
        return 1;
    }
    int result = 1;
    if (gpio(fd, RPI_GPIO_SET_SELECT, 16, RPI_GPIO_FUNC_OUT) == -1) goto done;
    for (unsigned i = 0; i < 20000u; ++i) {
        unsigned pull = i % 2u == 0 ? RPI_GPIO_PUD_UP : RPI_GPIO_PUD_DOWN;
        if (gpio(fd, RPI_GPIO_PUD, 1, pull) == -1) goto done;
    }
    if (gpio(fd, RPI_GPIO_WRITE, 16, 1) == -1) goto done;
    rpi_gpio_pwm_t pwm = {0};
    pwm.hdr.type = _IO_MSG;
    pwm.hdr.mgrid = RPI_GPIO_IOMGR;
    pwm.hdr.subtype = RPI_GPIO_PWM_SETUP;
    pwm.gpio = 16;
    pwm.range = 1024;
    pwm.frequency = 50;
    pwm.mode = RPI_PWM_MODE_MS;
    if (send_checked(fd, &pwm, sizeof(pwm)) == -1 ||
        gpio(fd, RPI_GPIO_PWM_DUTY, 16, 512) == -1) goto done;
    puts("PASS: 20000 pull changes, GPIO16 HIGH and PWM duty 512 completed during TX backpressure");
    result = 0;
done:
    if (close(fd) == -1) {
        perror("close /dev/gpio/msg");
        result = 1;
    }
    return result;
}
