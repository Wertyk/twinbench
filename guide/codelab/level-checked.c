#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#include <rpi_gpio.h>
#include <rpi_i2c.h>

static volatile sig_atomic_t running = 1;

static void stop(int number)
{
    (void)number;
    running = 0;
}

int main(void)
{
    struct sigaction action = {.sa_handler = stop};
    if (setvbuf(stdout, NULL, _IOLBF, 0) != 0 ||
        sigemptyset(&action.sa_mask) != 0 ||
        sigaction(SIGTERM, &action, NULL) != 0 ||
        sigaction(SIGINT, &action, NULL) != 0 ||
        rpi_gpio_setup(GPIO21, GPIO_OUT) != 0 ||
        rpi_gpio_output(GPIO21, GPIO_LOW) != 0) {
        fputs("LEVEL_SETUP_ERROR\n", stderr);
        return EXIT_FAILURE;
    }
    uint8_t bytes[2] = {0};
    int result = EXIT_SUCCESS;
    while (running) {
        const int status = smbus_read_block_data(1U, 0x31, 0xa1, bytes, 2U);
        if (status == I2C_SUCCESS) {
            const unsigned level = (unsigned)bytes[0] + (unsigned)bytes[1] * 256U;
            printf("LEVEL level_mm=%u\n", level);
        } else {
            puts("LEVEL_SENSOR_ERROR");
        }
        if (rpi_gpio_output(GPIO21, status == I2C_SUCCESS ? GPIO_LOW : GPIO_HIGH) != 0) {
            fputs("LEVEL_GPIO_ERROR\n", stderr);
            result = EXIT_FAILURE;
            break;
        }
        struct timespec remaining = {.tv_sec = 0, .tv_nsec = 200000000L};
        while (running && nanosleep(&remaining, &remaining) != 0) {
            if (errno != EINTR) {
                fputs("LEVEL_CLOCK_ERROR\n", stderr);
                result = EXIT_FAILURE;
                running = 0;
            }
        }
    }
    if (smbus_cleanup(1U) != I2C_SUCCESS || rpi_gpio_cleanup() != 0) {
        fputs("LEVEL_CLEANUP_ERROR\n", stderr);
        return EXIT_FAILURE;
    }
    return result;
}
