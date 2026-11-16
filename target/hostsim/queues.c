#include "hostsim.h"
#include <string.h>

_Static_assert(TB_HOSTSIM_QUEUE_CAPACITY >= 57u, "Handshake snapshot must fit");

tb_status_t tb_hostsim_send(void *context, const tb_link_frame_t *frame) {
    tb_hostsim_queues_t *queues = context;
    if (!queues->available || queues->tx_overflow) return TB_EIO;
    if (queues->tx_count == TB_HOSTSIM_QUEUE_CAPACITY) {
        queues->tx_overflow = true;
        queues->tx_failed_seq = frame->seq;
        return TB_EIO;
    }
    queues->tx[(queues->tx_head + queues->tx_count) % TB_HOSTSIM_QUEUE_CAPACITY] = *frame;
    ++queues->tx_count;
    return TB_OK;
}

tb_status_t tb_hostsim_event(void *context, const tb_event_t *event) {
    tb_hostsim_queues_t *queues = context;
    if (queues->event_count == TB_HOSTSIM_QUEUE_CAPACITY) {
        queues->event_overflow = true;
        return TB_EIO;
    }
    queues->events[(queues->event_head + queues->event_count) % TB_HOSTSIM_QUEUE_CAPACITY] = *event;
    ++queues->event_count;
    return TB_OK;
}

bool tb_hostsim_defer(tb_hostsim_queues_t *queues, const tb_link_frame_t *frame) {
    if (queues->deferred_count == TB_HOSTSIM_QUEUE_CAPACITY) return false;
    size_t i = queues->deferred_count;
    while (i > 0u && queues->deferred[i - 1u].t_ns > frame->t_ns) {
        queues->deferred[i] = queues->deferred[i - 1u];
        --i;
    }
    queues->deferred[i] = *frame;
    ++queues->deferred_count;
    return true;
}

bool tb_hostsim_due(tb_hostsim_queues_t *queues, uint64_t now, tb_link_frame_t *frame) {
    if (queues->deferred_count == 0u || queues->deferred[0].t_ns > now) return false;
    *frame = queues->deferred[0];
    --queues->deferred_count;
    memmove(queues->deferred, queues->deferred + 1,
            queues->deferred_count * sizeof(queues->deferred[0]));
    return true;
}

void tb_hostsim_disconnect(tb_hostsim_queues_t *queues, tb_core_t *core) {
    queues->available = false;
    queues->tx_overflow = false;
    queues->tx_head = 0;
    queues->tx_count = 0;
    queues->deferred_count = 0;
    tb_link_session_reset(core);
}
