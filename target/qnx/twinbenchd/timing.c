#include "server.h"

#include <errno.h>
#include <time.h>
#include <sys/neutrino.h>

unsigned tb_timing_deadlines(tb_server_t *server, uint64_t *deadline, uint64_t *fall) {
    *deadline = *fall = UINT64_MAX;
    bool timed = tb_hcsr04_next_deadline(server->core, deadline) == TB_OK;
    bool falling = tb_hcsr04_next_fall(server->core, fall) == TB_OK;
    return (timed ? TB_TIMING_ANY_WORK : 0u) | (falling ? TB_TIMING_FALL : 0u);
}

void *tb_timing_thread(void *context) {
    tb_server_t *server = context;
    struct sched_param initial;
    int policy = SchedGet(0, 0, &initial);
    int error = policy == -1 ? errno : EOK;
    if (error == EOK && (policy != SCHED_RR || initial.sched_priority != TB_TIMING_PRIORITY)) error = EINVAL;
    if (error == EOK) error = pthread_mutex_lock(&server->mutex);
    if (error != EOK) {
        server->timing_error = error;
        return NULL;
    }
    for (;;) {
        tb_hcsr04_expire(server->core);
        uint64_t deadline, fall;
        unsigned pending = tb_timing_deadlines(server, &deadline, &fall);
        server->timing_deadline = deadline;
        server->timing_fall_deadline = fall;
        server->timing_pending = pending;
        if ((pending & TB_TIMING_ANY_WORK) == 0u) {
            error = pthread_cond_wait(&server->timing_changed, &server->mutex);
        } else {
            uint64_t now = tb_now_ns(server);
            bool precise = server->cpu_count > 1u && (pending & TB_TIMING_FALL) != 0u;
            bool near_fall = precise && (fall <= now || fall - now <= TB_TIMING_SPIN_GUARD_NS);
            if (!near_fall) {
                uint64_t coarse = deadline;
                if (precise && fall - TB_TIMING_SPIN_GUARD_NS < coarse)
                    coarse = fall - TB_TIMING_SPIN_GUARD_NS;
                struct timespec when = {
                    .tv_sec = (time_t)(coarse / UINT64_C(1000000000)),
                    .tv_nsec = (long)(coarse % UINT64_C(1000000000))
                };
                error = pthread_cond_timedwait(&server->timing_changed, &server->mutex, &when);
            } else {
                /* Stop at any work, including another sensor's rise or PHYS.
                 * Presence bits distinguish no deadline from UINT64_MAX. */
                (void)pthread_mutex_unlock(&server->mutex);
                while (now < deadline && server->timing_deadline == deadline &&
                       server->timing_fall_deadline == fall && server->timing_pending == pending) {
                    now = tb_now_ns(server);
                }
                error = pthread_mutex_lock(&server->mutex);
                if (error != EOK) {
                    server->timing_error = error;
                    return NULL;
                }
                /* Re-read the core on every iteration, including invalidation. */
            }
        }
        if (error != EOK && error != ETIMEDOUT) {
            server->timing_error = error;
            (void)pthread_mutex_unlock(&server->mutex);
            return NULL;
        }
    }
}
