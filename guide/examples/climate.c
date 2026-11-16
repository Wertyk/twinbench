#include "climate.h"

#include <errno.h>
#include <inttypes.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#include <rpi_gpio.h>
#include <rpi_i2c.h>

_Static_assert(ATOMIC_BOOL_LOCK_FREE == 2, "Signal handler requires lock-free atomic bool");
static atomic_bool running = true;

static void stop(int number)
{
    (void)number;
    atomic_store_explicit(&running, false, memory_order_relaxed);
}

struct timespec climate_now(void)
{
    struct timespec value;
    if (clock_gettime(CLOCK_MONOTONIC, &value) != 0) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }
    return value;
}

struct timespec climate_after(struct timespec start, long milliseconds)
{
    start.tv_sec += milliseconds / 1000L;
    start.tv_nsec += (milliseconds % 1000L) * 1000000L;
    if (start.tv_nsec >= 1000000000L) {
        start.tv_sec++;
        start.tv_nsec -= 1000000000L;
    }
    return start;
}

uint64_t climate_elapsed_ns(struct timespec start, struct timespec end)
{
    const int64_t seconds = (int64_t)end.tv_sec - (int64_t)start.tv_sec;
    const int64_t nanoseconds = (int64_t)end.tv_nsec - (int64_t)start.tv_nsec;
    return (uint64_t)(seconds * INT64_C(1000000000) + nanoseconds);
}

void climate_wait_until(struct timespec deadline)
{
    int error;
    do {
        error = clock_nanosleep(CLOCK_MONOTONIC, (int)TIMER_ABSTIME, &deadline, NULL);
    } while (error == EINTR && climate_running());
    if (error != 0 && error != EINTR) {
        errno = error;
        perror("clock_nanosleep");
        exit(EXIT_FAILURE);
    }
}

bool climate_init(void)
{
    struct sigaction action = {.sa_handler = stop};
    if (setvbuf(stdout, NULL, _IOLBF, 0) != 0 ||
        sigemptyset(&action.sa_mask) != 0 ||
        sigaction(SIGTERM, &action, NULL) != 0 ||
        sigaction(SIGINT, &action, NULL) != 0 ||
        rpi_gpio_setup(GPIO21, GPIO_OUT) != 0 ||
        rpi_gpio_output(GPIO21, GPIO_LOW) != 0 ||
        rpi_gpio_setup(GPIO16, GPIO_OUT) != 0) {
        perror("climate_init");
        return false;
    }
    printf("CLIMATE_CONFIG bus=1 address=0x44 heartbeat_pin=16 alarm_pin=21 "
           "heartbeat_interval_ms=%ld sensor_wait_ms=%ld conversion_ms=%ld\n",
           HEARTBEAT_MS, SENSOR_WAIT_MS, SENSOR_CONVERSION_MS);
    return true;
}

bool climate_running(void)
{
    return atomic_load_explicit(&running, memory_order_relaxed);
}

bool climate_outputs(bool heartbeat, bool alarm)
{
    if (rpi_gpio_output(GPIO16, heartbeat ? GPIO_HIGH : GPIO_LOW) != 0 ||
        rpi_gpio_output(GPIO21, alarm ? GPIO_HIGH : GPIO_LOW) != 0) {
        perror("climate_outputs");
        return false;
    }
    return true;
}

void climate_close(void)
{
    if (smbus_cleanup(1U) != I2C_SUCCESS || rpi_gpio_cleanup() != 0) {
        fputs("CLIMATE_CLEANUP_FAILED\n", stderr);
    }
}

struct reading climate_read(void)
{
    const struct timespec start = climate_now();
    struct reading value = {0};
    const uint8_t command[2] = {0x2c, 0x06};
    uint8_t bytes[6];
    if (smbus_write_block(1U, 0x44, command, 2U) != I2C_SUCCESS) {
        goto completed;
    }
    climate_wait_until(climate_after(climate_now(), SENSOR_CONVERSION_MS));
    if (smbus_read_block(1U, 0x44, bytes, 6U) != I2C_SUCCESS) {
        goto completed;
    }
    const unsigned temperature = (unsigned)bytes[0] * 256U + bytes[1];
    const unsigned humidity = (unsigned)bytes[3] * 256U + bytes[4];
    value = (struct reading){
        .valid = true,
        .temperature_c = (double)temperature * (175.0 / 65535.0) - 45.0,
        .humidity_pct = (double)humidity * (100.0 / 65535.0),
    };
completed:
    value.duration_ns = climate_elapsed_ns(start, climate_now());
    return value;
}

void climate_print(struct reading value)
{
    printf("CLIMATE_READ valid=%d duration_ns=%" PRIu64 "\n", value.valid ? 1 : 0, value.duration_ns);
    if (value.valid) {
        printf("CLIMATE temperature_c=%.2f humidity_pct=%.2f\n", value.temperature_c, value.humidity_pct);
    } else {
        puts("CLIMATE_SENSOR_ERROR");
    }
}
