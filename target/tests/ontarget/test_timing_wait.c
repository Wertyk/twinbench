/* Isolated QNX wait calibration; no sensor or transport logic. */
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <sys/neutrino.h>
#include <stdio.h>
#include <stdlib.h>
#include <signal.h>
#include <time.h>
#include "../../qnx/twinbenchd/server.h"

#define BASELINE_COUNT 1000u
#define SERIES_COUNT 256u
static pthread_mutex_t mutex;
static pthread_cond_t changed;
static uint64_t guard_ns;
static uint64_t coarse_interval_ns = UINT64_C(5000000);
static size_t baseline_count = BASELINE_COUNT;
static uint64_t late[BASELINE_COUNT], cpu[BASELINE_COUNT];
static uint64_t rise[4][SERIES_COUNT], fall[4][SERIES_COUNT], cost[4][SERIES_COUNT];
static uint64_t share[4][SERIES_COUNT];
static const uint64_t widths[] = {116618, 5830904, 14577259, 23323615};
static int failure;
static bool high_resolution;
static timer_t precise_timer;
static sigset_t timer_signals;

static uint64_t stamp(clockid_t clock) {
    struct timespec time;
    if (clock_gettime(clock, &time) != 0) {
        failure = errno;
        return 0;
    }
    return (uint64_t)time.tv_sec * UINT64_C(1000000000) + (uint64_t)time.tv_nsec;
}

static void wait_until(uint64_t deadline, bool falling) {
    uint64_t now = stamp(CLOCK_MONOTONIC);
    if (high_resolution) {
        struct itimerspec when = {
            .it_value = {.tv_sec = (time_t)(deadline / UINT64_C(1000000000)),
                         .tv_nsec = (long)(deadline % UINT64_C(1000000000))}
        };
        if (timer_settime(precise_timer, (int)TIMER_ABSTIME, &when, NULL) == -1) {
            failure = errno;
            return;
        }
        (void)pthread_mutex_unlock(&mutex);
        if (sigwaitinfo(&timer_signals, NULL) != SIGUSR1) failure = errno;
        (void)pthread_mutex_lock(&mutex);
        return;
    }
    uint64_t guard = falling ? guard_ns : 0;
    if (deadline > now && deadline - now > guard) {
        uint64_t coarse = deadline - guard;
        struct timespec when = {.tv_sec = (time_t)(coarse / UINT64_C(1000000000)),
                                .tv_nsec = (long)(coarse % UINT64_C(1000000000))};
        int error = pthread_cond_timedwait(&changed, &mutex, &when);
        if (error != ETIMEDOUT && error != EOK) failure = error;

    }
    (void)pthread_mutex_unlock(&mutex);
    if (falling)
        while (stamp(CLOCK_MONOTONIC) < deadline && failure == 0) {}
    (void)pthread_mutex_lock(&mutex);
}

static void *measure(void *unused) {
    (void)unused;
    (void)pthread_mutex_lock(&mutex);
    if (guard_ns == 0 && !high_resolution) {
        for (size_t i = 0; i < baseline_count && failure == 0; ++i) {
            uint64_t before = stamp(CLOCK_THREAD_CPUTIME_ID);
            uint64_t deadline = stamp(CLOCK_MONOTONIC) + coarse_interval_ns;
            wait_until(deadline, false);
            late[i] = stamp(CLOCK_MONOTONIC) - deadline;
            cpu[i] = stamp(CLOCK_THREAD_CPUTIME_ID) - before;
        }
    } else {
        for (size_t d = 0; d < 4u; ++d) {
            for (size_t i = 0; i < SERIES_COUNT && failure == 0; ++i) {
                uint64_t before = stamp(CLOCK_THREAD_CPUTIME_ID);
                uint64_t started = stamp(CLOCK_MONOTONIC);
                uint64_t deadline = started + TB_HCSR04_RISE_DELAY_NS;
                wait_until(deadline, false);
                uint64_t actual = stamp(CLOCK_MONOTONIC);
                rise[d][i] = actual - deadline;
                wait_until(actual + widths[d], true);
                fall[d][i] = stamp(CLOCK_MONOTONIC) - actual - widths[d];
                cost[d][i] = stamp(CLOCK_THREAD_CPUTIME_ID) - before;
                uint64_t cycle = UINT64_C(100000000) + stamp(CLOCK_MONOTONIC) - started;
                share[d][i] = cost[d][i] * UINT64_C(1000000) / cycle;
            }
        }
    }
    (void)pthread_mutex_unlock(&mutex);
    return NULL;
}

static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static void report(const char *name, uint64_t *values, size_t count) {
    uint64_t sum = 0;
    for (size_t i = 0; i < count; ++i) sum += values[i];
    qsort(values, count, sizeof(values[0]), compare);
    printf("%s n=%zu min_ns=%" PRIu64 " p05_ns=%" PRIu64 " median_ns=%" PRIu64
           " p95_ns=%" PRIu64 " p99_ns=%" PRIu64 " max_ns=%" PRIu64 " mean_ns=%" PRIu64 "\n",
           name, count, values[0], values[(count * 5u + 99u) / 100u - 1u], values[count / 2u],
           values[(count * 95u + 99u) / 100u - 1u], values[(count * 99u + 99u) / 100u - 1u],
           values[count - 1u], sum / count);
}

int main(int argc, char **argv) {
    if (argc != 2 && argc != 3 && argc != 4) return 2;
    if (argc == 3) {
        if (strcmp(argv[2], "--high-resolution") != 0) return 2;
        high_resolution = true;
    }
    char *end;
    guard_ns = strtoull(argv[1], &end, 10);
    if (*end != '\0' || guard_ns > UINT64_C(20000000)) return 2;
    if (argc == 4) {
        coarse_interval_ns = strtoull(argv[2], &end, 10);
        if (*end != '\0' || coarse_interval_ns > UINT64_C(40000000)) return 2;
        unsigned long count = strtoul(argv[3], &end, 10);
        if (*end != '\0' || count == 0 || count > BASELINE_COUNT) return 2;
        baseline_count = (size_t)count;
    }
    struct timespec resolution;
    if (clock_getres(CLOCK_MONOTONIC, &resolution) != 0) return 2;
    printf("CLOCK_MONOTONIC resolution_ns=%" PRIu64 " guard_ns=%" PRIu64 "\n",
           (uint64_t)resolution.tv_sec * UINT64_C(1000000000) + (uint64_t)resolution.tv_nsec, guard_ns);
    printf("COARSE_INTERVAL ns=%" PRIu64 " count=%zu high_resolution=%u\n",
           coarse_interval_ns, baseline_count, high_resolution ? 1u : 0u);
    if (high_resolution) {
        sigemptyset(&timer_signals);
        sigaddset(&timer_signals, SIGUSR1);
        if (pthread_sigmask(SIG_BLOCK, &timer_signals, NULL) != EOK) return 2;
        struct sigevent event;
        SIGEV_SIGNAL_INIT(&event, SIGUSR1);
        if (timer_create(CLOCK_MONOTONIC, &event, &precise_timer) == -1) return 2;
        struct itimerspec tolerance = {.it_value = {.tv_nsec = 1}};
        if (timer_settime(precise_timer, TIMER_TOLERANCE, &tolerance, NULL) == -1) {
            printf("INCONCLUSIVE high-resolution timer errno=%d\n", errno);
            return 2;
        }
    }
    pthread_mutexattr_t ma;
    pthread_condattr_t ca;
    pthread_attr_t attr;
    struct sched_param schedule = {.sched_priority = 30};
    int error = pthread_mutexattr_init(&ma);
    if (error == EOK) error = pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    if (error == EOK) error = pthread_mutex_init(&mutex, &ma);
    if (error == EOK) error = pthread_condattr_init(&ca);
    if (error == EOK) error = pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
    if (error == EOK) error = pthread_cond_init(&changed, &ca);
    if (error == EOK) error = pthread_attr_init(&attr);
    if (error == EOK) error = pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
    if (error == EOK) error = pthread_attr_setschedpolicy(&attr, SCHED_RR);
    if (error == EOK) error = pthread_attr_setschedparam(&attr, &schedule);
    pthread_t worker;
    if (error == EOK) error = pthread_create(&worker, &attr, measure, NULL);
    if (error == EOK) error = pthread_join(worker, NULL);
    if (high_resolution) (void)timer_delete(precise_timer);
    if (error != EOK || failure != 0) {
        printf("INCONCLUSIVE wait calibration error=%d clock_error=%d\n", error, failure);
        return 2;
    }
    if (guard_ns == 0 && !high_resolution) {
        size_t beyond_guard = 0;
        for (size_t i = 0; i < baseline_count; ++i)
            if (late[i] > TB_TIMING_SPIN_GUARD_NS) ++beyond_guard;
        printf("COARSE_GUARD_MISSES threshold_ns=%" PRIu64 " count=%zu n=%zu\n",
               TB_TIMING_SPIN_GUARD_NS, beyond_guard, baseline_count);
        report("COARSE_LATE", late, baseline_count);
        report("COARSE_CPU", cpu, baseline_count);
    } else {
        for (size_t d = 0; d < 4u; ++d) {
            printf("WAIT_SERIES width_ns=%" PRIu64 " sample_cycle_ns=%" PRIu64 "\n",
                   widths[d], widths[d] + UINT64_C(100000000) + TB_HCSR04_RISE_DELAY_NS);
            report("RISE_LATE", rise[d], SERIES_COUNT);
            report("FALL_LATE", fall[d], SERIES_COUNT);
            report("CPU_PER_MEASUREMENT", cost[d], SERIES_COUNT);
            qsort(share[d], SERIES_COUNT, sizeof(share[d][0]), compare);
            printf("CPU_SHARE_PPM_ONE_CPU n=%u median_ppm=%" PRIu64 " p95_ppm=%" PRIu64
                   " max_ppm=%" PRIu64 "\n", SERIES_COUNT, share[d][SERIES_COUNT / 2u],
                   share[d][(SERIES_COUNT * 95u + 99u) / 100u - 1u], share[d][SERIES_COUNT - 1u]);
        }
    }
    return 0;
}
