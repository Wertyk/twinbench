/* Deterministic wait-policy controls linked with the real timing thread. */
#include "../../qnx/twinbenchd/server.h"

#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

int __real_pthread_mutex_lock(pthread_mutex_t *);
int __wrap_pthread_mutex_lock(pthread_mutex_t *);
int __real_pthread_mutex_unlock(pthread_mutex_t *);
int __wrap_pthread_mutex_unlock(pthread_mutex_t *);
int __wrap_pthread_cond_wait(pthread_cond_t *, pthread_mutex_t *);
int __wrap_pthread_cond_timedwait(pthread_cond_t *, pthread_mutex_t *, const struct timespec *);

static tb_server_t server;
static uint64_t now_ns, first_wait, fall_stamp;
static unsigned timed_waits, idle_waits, unlocked_reads, locked_reads;
static bool running, core_locked;
static bool advance_wait, reset_during_spin;
static uint64_t second_rise, second_fall;

uint64_t tb_now_ns(void *context) {
    (void)context;
    if (running) {
        now_ns += 1000u;
        if (core_locked) ++locked_reads;
        else {
            ++unlocked_reads;
            if (reset_during_spin) {
                reset_during_spin = false;
                running = false;
                (void)pthread_mutex_lock(&server.mutex);
                tb_link_session_reset(server.core);
                uint64_t deadline, fall;
                server.timing_pending = tb_timing_deadlines(&server, &deadline, &fall);
                server.timing_deadline = deadline;
                server.timing_fall_deadline = fall;
                (void)pthread_mutex_unlock(&server.mutex);
                running = true;
            }
        }
    }
    return now_ns;
}

int __wrap_pthread_mutex_lock(pthread_mutex_t *mutex) {
    int error = __real_pthread_mutex_lock(mutex);
    if (error == EOK && mutex == &server.mutex) core_locked = true;
    return error;
}

int __wrap_pthread_mutex_unlock(pthread_mutex_t *mutex) {
    int error = __real_pthread_mutex_unlock(mutex);
    if (error == EOK && mutex == &server.mutex) core_locked = false;
    return error;
}

int __wrap_pthread_cond_wait(pthread_cond_t *condition, pthread_mutex_t *mutex) {
    (void)condition; (void)mutex;
    ++idle_waits;
    return EINVAL;
}

int __wrap_pthread_cond_timedwait(pthread_cond_t *condition, pthread_mutex_t *mutex,
                                 const struct timespec *when) {
    (void)condition; (void)mutex;
    if (timed_waits++ == 0)
        first_wait = (uint64_t)when->tv_sec * UINT64_C(1000000000) + (uint64_t)when->tv_nsec;
    if (advance_wait) {
        now_ns = (uint64_t)when->tv_sec * UINT64_C(1000000000) + (uint64_t)when->tv_nsec;
        return ETIMEDOUT;
    }
    return EINVAL;
}

static tb_status_t event(void *context, const tb_event_t *value) {
    (void)context; (void)value;
    return TB_OK;
}

static tb_status_t frame(void *context, const tb_link_frame_t *value) {
    (void)context;
    if (value->type == TB_LINK_NOTICE) {
        if (value->payload.notice.pin == 25 && value->payload.notice.level == 0)
            fall_stamp = value->t_ns;
        if (value->payload.notice.pin == 24) {
            if (value->payload.notice.level == 1) second_rise = value->t_ns;
            else second_fall = value->t_ns;
        }
    }
    return TB_OK;
}

static bool prepare(unsigned cpus, bool falling, uint32_t distance, uint64_t *deadline) {
    memset(&server, 0, sizeof(server));
    now_ns = 1000000; first_wait = UINT64_MAX; fall_stamp = 0;
    timed_waits = idle_waits = unlocked_reads = locked_reads = 0;
    running = core_locked = false;
    advance_wait = reset_during_spin = false;
    second_rise = second_fall = 0;
    pthread_mutexattr_t attr;
    if (pthread_mutexattr_init(&attr) != EOK ||
        pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_INHERIT) != EOK ||
        pthread_mutex_init(&server.mutex, &attr) != EOK) return false;
    (void)pthread_mutexattr_destroy(&attr);
    tb_ports_t ports = {&server, tb_now_ns, event, frame};
    if (tb_core_init(&server.storage, &ports, &server.core) != TB_OK ||
        tb_hcsr04_configure(server.core, 13, 25) != TB_OK ||
        tb_hcsr04_configure(server.core, 12, 24) != TB_OK) return false;
    tb_link_frame_t hello = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO,
                             .payload.hello = {.role = TB_ROLE_HOST, .gpio_count = TB_GPIO_COUNT,
                                               .pwm_range = TB_PWM_RANGE, .capabilities = TB_CAP_ALL}};
    if (tb_link_receive(server.core, &hello) != TB_OK) return false;
    tb_link_frame_t physical = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                                .payload.phys = {13, TB_PHYS_DISTANCE_MM, distance}};
    if (tb_link_receive(server.core, &physical) != TB_OK) return false;
    tb_gpio_result_t result;
    tb_gpio_command_t command = {.kind = TB_GPIO_SET_SELECT, .pin = 13,
                                 .argument.select = TB_SELECT_OUTPUT};
    if (tb_gpio_execute(server.core, &command, &result) != TB_OK) return false;
    command.kind = TB_GPIO_WRITE; command.argument.level = 1;
    if (tb_gpio_execute(server.core, &command, &result) != TB_OK) return false;
    now_ns += 10000;
    command.argument.level = 0;
    if (tb_gpio_execute(server.core, &command, &result) != TB_OK ||
        tb_hcsr04_next_deadline(server.core, deadline) != TB_OK) return false;
    if (falling) {
        now_ns = *deadline;
        tb_hcsr04_expire(server.core);
        if (tb_hcsr04_next_deadline(server.core, deadline) != TB_OK) return false;
    }
    server.sensor_count = 2;
    server.cpu_count = cpus;
    return true;
}

static bool other_work_and_reset(void) {
    uint64_t deadline;
    if (!prepare(2, true, 4000, &deadline)) return false;
    uint64_t wanted_rise = deadline - UINT64_C(500000);
    now_ns = wanted_rise - TB_HCSR04_RISE_DELAY_NS - UINT64_C(10000);
    tb_link_frame_t physical = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                                .payload.phys = {12, TB_PHYS_DISTANCE_MM, 20}};
    tb_gpio_result_t result;
    tb_gpio_command_t command = {.kind = TB_GPIO_SET_SELECT, .pin = 12,
                                 .argument.select = TB_SELECT_OUTPUT};
    bool ready = tb_link_receive(server.core, &physical) == TB_OK &&
                 tb_gpio_execute(server.core, &command, &result) == TB_OK;
    command.kind = TB_GPIO_WRITE; command.argument.level = 1;
    ready = ready && tb_gpio_execute(server.core, &command, &result) == TB_OK;
    now_ns += UINT64_C(10000); command.argument.level = 0;
    ready = ready && tb_gpio_execute(server.core, &command, &result) == TB_OK;
    advance_wait = running = true;
    if (ready) (void)tb_timing_thread(&server);
    running = false;
    bool good = ready && second_rise >= wanted_rise && second_rise - wanted_rise < 10000u &&
                second_fall >= second_rise + 116618u && second_fall - second_rise < 126618u &&
                fall_stamp >= deadline && fall_stamp - deadline < 10000u;
    (void)pthread_mutex_destroy(&server.mutex);
    if (!prepare(2, true, 20, &deadline)) return false;
    reset_during_spin = running = true;
    (void)tb_timing_thread(&server);
    running = false;
    good = good && !reset_during_spin && fall_stamp == 0 && idle_waits == 1 && unlocked_reads < 10u;
    (void)pthread_mutex_destroy(&server.mutex);
    return good;
}

int main(void) {
    unsigned failed = 0;
    struct sched_param schedule = {.sched_priority = TB_TIMING_PRIORITY};
    if (pthread_setschedparam(pthread_self(), SCHED_RR, &schedule) != EOK) return 2;
    puts("1..5");
    for (unsigned index = 0; index < 5u; ++index) {
        bool falling = index >= 2u;
        unsigned cpus = index == 1u || index == 3u ? 1u : 2u;
        uint64_t deadline = 0;
        bool ready = prepare(cpus, falling, index == 4u ? 20u : 4000u, &deadline);
        uint64_t rise = now_ns;
        running = true;
        if (ready) (void)tb_timing_thread(&server);
        running = false;
        bool good;
        if (index == 4u) {
            good = ready && timed_waits == 0 && idle_waits == 1 && unlocked_reads > 0 &&
                   locked_reads < 12u && fall_stamp >= deadline && fall_stamp - rise >= 116618u &&
                   fall_stamp - deadline < 10000u;
        } else {
            uint64_t wanted = falling && cpus > 1u ? deadline - TB_TIMING_SPIN_GUARD_NS : deadline;
            good = ready && timed_waits == 1 && first_wait == wanted && unlocked_reads == 0;
        }
        printf("%s %u - %s cpus=%u timed=%u spin_reads=%u locked_reads=%u\n",
               good ? "ok" : "not ok", index + 1u, falling ? "fall wait" : "rise blocks", cpus,
               timed_waits, unlocked_reads, locked_reads);
        if (!good) ++failed;
        (void)pthread_mutex_destroy(&server.mutex);
    }
    if (!other_work_and_reset()) {
        puts("# WAIT_POLICY: other-sensor work or session reset was missed");
        ++failed;
    }
    return failed == 0u ? 0 : 1;
}
