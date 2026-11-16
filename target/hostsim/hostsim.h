#ifndef TB_HOSTSIM_H
#define TB_HOSTSIM_H

#include "tb_core.h"
#include <stdbool.h>

#define TB_HOSTSIM_QUEUE_CAPACITY 128u
#define TB_HOSTSIM_LINE_CAPACITY 1152u

typedef struct {
    tb_link_frame_t tx[TB_HOSTSIM_QUEUE_CAPACITY];
    tb_link_frame_t deferred[TB_HOSTSIM_QUEUE_CAPACITY];
    tb_event_t events[TB_HOSTSIM_QUEUE_CAPACITY];
    size_t tx_head, tx_count, deferred_count, event_head, event_count;
    bool available, event_overflow, tx_overflow;
    uint32_t tx_failed_seq;
} tb_hostsim_queues_t;

tb_status_t tb_hostsim_send(void *context, const tb_link_frame_t *frame);
tb_status_t tb_hostsim_event(void *context, const tb_event_t *event);
bool tb_hostsim_defer(tb_hostsim_queues_t *queues, const tb_link_frame_t *frame);
bool tb_hostsim_due(tb_hostsim_queues_t *queues, uint64_t now, tb_link_frame_t *frame);
void tb_hostsim_disconnect(tb_hostsim_queues_t *queues, tb_core_t *core);

/* Returns TB_EINVAL for syntax/width errors before calling the core. */
tb_status_t tb_hostsim_command(tb_core_t *core, char *line, uint64_t now,
                              uint64_t *value, bool *quit);

#endif
