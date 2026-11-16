#include "climate.h"

#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>

struct sensor {
    pthread_mutex_t mutex;
    pthread_cond_t changed;
    bool busy;
    bool ready;
    bool stop;
    atomic_bool failed;
    struct reading value;
};

static bool thread_ok(int error)
{
    if (error == 0) {
        return true;
    }
    errno = error;
    perror("climate_thread");
    return false;
}

static void *poll_sensor(void *argument)
{
    struct sensor *sensor = argument;
    if (!thread_ok(pthread_mutex_lock(&sensor->mutex))) {
        atomic_store(&sensor->failed, true);
        return NULL;
    }
    while (!sensor->stop) {
        while (!sensor->busy && !sensor->stop) {
            if (!thread_ok(pthread_cond_wait(&sensor->changed, &sensor->mutex))) {
                atomic_store(&sensor->failed, true);
                goto unlocked;
            }
        }
        if (sensor->stop) {
            break;
        }
        if (!thread_ok(pthread_mutex_unlock(&sensor->mutex))) {
            atomic_store(&sensor->failed, true);
            return NULL;
        }
        const struct reading value = climate_read();
        if (!thread_ok(pthread_mutex_lock(&sensor->mutex))) {
            atomic_store(&sensor->failed, true);
            return NULL;
        }
        sensor->value = value;
        sensor->busy = false;
        sensor->ready = true;
        if (!thread_ok(pthread_cond_signal(&sensor->changed))) {
            atomic_store(&sensor->failed, true);
            break;
        }
    }
unlocked:
    if (!thread_ok(pthread_mutex_unlock(&sensor->mutex))) {
        atomic_store(&sensor->failed, true);
    }
    return NULL;
}

static bool await_reading(struct sensor *sensor, struct timespec deadline, bool *ready, struct reading *value)
{
    if (!thread_ok(pthread_mutex_lock(&sensor->mutex))) {
        return false;
    }
    bool ok = true;
    if (!sensor->busy && !sensor->ready) {
        sensor->busy = true;
        ok = thread_ok(pthread_cond_signal(&sensor->changed));
    }
    while (ok && !sensor->ready && climate_running() && !atomic_load(&sensor->failed)) {
        const int error = pthread_cond_timedwait(&sensor->changed, &sensor->mutex, &deadline);
        if (error == ETIMEDOUT) {
            break;
        }
        ok = thread_ok(error);
    }
    *ready = sensor->ready;
    *value = sensor->value;
    sensor->ready = false;
    if (!thread_ok(pthread_mutex_unlock(&sensor->mutex))) {
        ok = false;
    }
    return ok && !atomic_load(&sensor->failed);
}

static bool stop_sensor(struct sensor *sensor, pthread_t worker)
{
    const struct timespec start = climate_now();
    // A broken synchronization object cannot safely outlive this stack frame.
    if (!thread_ok(pthread_mutex_lock(&sensor->mutex))) {
        abort();
    }
    sensor->stop = true;
    const bool signalled = thread_ok(pthread_cond_signal(&sensor->changed));
    if (!thread_ok(pthread_mutex_unlock(&sensor->mutex)) || !signalled ||
        !thread_ok(pthread_join(worker, NULL))) {
        abort();
    }
    printf("CLIMATE_STOPPED join_ns=%" PRIu64 "\n", climate_elapsed_ns(start, climate_now()));
    return !atomic_load(&sensor->failed);
}

int main(void)
{
    if (!climate_init()) {
        return EXIT_FAILURE;
    }
    struct sensor sensor = {0};
    pthread_condattr_t attributes;
    pthread_t worker;
    sigset_t stop_signals;
    int result = EXIT_FAILURE;
    bool mutex_ready = false;
    bool attributes_ready = false;
    bool condition_ready = false;
    bool worker_started = false;
    if (sigemptyset(&stop_signals) != 0 || sigaddset(&stop_signals, SIGINT) != 0 ||
        sigaddset(&stop_signals, SIGTERM) != 0) {
        perror("climate_signal_mask");
        goto cleanup;
    }
    // The worker inherits the blocked mask; only main unmasks stop signals.
    if (!thread_ok(pthread_sigmask(SIG_BLOCK, &stop_signals, NULL))) {
        goto cleanup;
    }
    if (!thread_ok(pthread_mutex_init(&sensor.mutex, NULL))) {
        goto cleanup;
    }
    mutex_ready = true;
    if (!thread_ok(pthread_condattr_init(&attributes))) {
        goto cleanup;
    }
    attributes_ready = true;
    if (!thread_ok(pthread_condattr_setclock(&attributes, CLOCK_MONOTONIC)) ||
        !thread_ok(pthread_cond_init(&sensor.changed, &attributes))) {
        goto cleanup;
    }
    condition_ready = true;
    if (!thread_ok(pthread_create(&worker, NULL, poll_sensor, &sensor))) {
        goto cleanup;
    }
    worker_started = true;
    if (!thread_ok(pthread_sigmask(SIG_UNBLOCK, &stop_signals, NULL))) {
        goto cleanup;
    }
    result = EXIT_SUCCESS;
    bool heartbeat = false;
    bool alarm = false;
    while (climate_running()) {
        const struct timespec start = climate_now();
        const struct timespec deadline = climate_after(start, SENSOR_WAIT_MS);
        heartbeat = !heartbeat;
        if (!climate_outputs(heartbeat, alarm)) {
            result = EXIT_FAILURE;
            break;
        }
        bool ready;
        struct reading value;
        if (!await_reading(&sensor, deadline, &ready, &value)) {
            result = EXIT_FAILURE;
            break;
        }
        if (ready) {
            climate_print(value);
        }
        alarm = !ready || !value.valid;
        if (!climate_outputs(heartbeat, alarm)) {
            result = EXIT_FAILURE;
            break;
        }
        climate_wait_until(climate_after(start, HEARTBEAT_MS));
    }
cleanup:
    if (worker_started && !stop_sensor(&sensor, worker)) {
        result = EXIT_FAILURE;
    }
    if (condition_ready && !thread_ok(pthread_cond_destroy(&sensor.changed))) {
        result = EXIT_FAILURE;
    }
    if (attributes_ready && !thread_ok(pthread_condattr_destroy(&attributes))) {
        result = EXIT_FAILURE;
    }
    if (mutex_ready && !thread_ok(pthread_mutex_destroy(&sensor.mutex))) {
        result = EXIT_FAILURE;
    }
    climate_close();
    return result;
}
