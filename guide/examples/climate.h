#ifndef CLIMATE_H
#define CLIMATE_H

#include <stdbool.h>
#include <stdint.h>
#include <time.h>

#define HEARTBEAT_MS 200L
#define SENSOR_WAIT_MS 150L
#define SENSOR_CONVERSION_MS 15L

struct reading {
    bool valid;
    double temperature_c;
    double humidity_pct;
    uint64_t duration_ns;
};

bool climate_init(void);
bool climate_running(void);
bool climate_outputs(bool heartbeat, bool alarm);
void climate_close(void);
struct reading climate_read(void);
void climate_print(struct reading value);
struct timespec climate_now(void);
struct timespec climate_after(struct timespec start, long milliseconds);
uint64_t climate_elapsed_ns(struct timespec start, struct timespec end);
void climate_wait_until(struct timespec deadline);

#endif
