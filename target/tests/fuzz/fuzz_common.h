#ifndef TB_FUZZ_COMMON_H
#define TB_FUZZ_COMMON_H

#include "tb_core.h"

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* One core instance behind stub ports, rebuilt for every generated input. */
typedef struct {
    tb_core_storage_t storage;
    tb_core_t *core;
    uint64_t now;
    tb_status_t send_status, event_status;
} tb_fuzz_bench_t;

typedef struct {
    const uint8_t *data;
    size_t size;
} tb_fuzz_input_t;

/* Exhausted input reads as zero, so every prefix is a valid input. */
static inline uint8_t fuzz_u8(tb_fuzz_input_t *input) {
    if (input->size == 0u) {
        return 0u;
    }
    --input->size;
    return *input->data++;
}

static inline uint64_t fuzz_now(void *context) {
    return ((tb_fuzz_bench_t *)context)->now;
}

static inline tb_status_t fuzz_event(void *context, const tb_event_t *event) {
    (void)event;
    return ((tb_fuzz_bench_t *)context)->event_status;
}

/* The shell sends core frames verbatim, so every emitted frame must encode. */
static inline tb_status_t fuzz_send(void *context, const tb_link_frame_t *frame) {
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    if (tb_link_encode(frame, bytes, sizeof(bytes), &written) != TB_LINK_OK) {
        abort();
    }
    return ((tb_fuzz_bench_t *)context)->send_status;
}

/* Bit 0 fails link_send, bit 1 fails deliver_event: both must leave results intact. */
static inline void fuzz_bench_init(tb_fuzz_bench_t *bench, uint8_t setup) {
    memset(bench, 0, sizeof(*bench));
    bench->now = 1000u;
    bench->send_status = (setup & 1u) != 0u ? TB_EIO : TB_OK;
    bench->event_status = (setup & 2u) != 0u ? TB_EIO : TB_OK;
    const tb_ports_t ports = {bench, fuzz_now, fuzz_event, fuzz_send};
    if (tb_core_init(&bench->storage, &ports, &bench->core) != TB_OK) {
        abort();
    }
}

static inline void fuzz_connect(tb_fuzz_bench_t *bench, uint32_t capabilities) {
    tb_link_frame_t hello = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO, .seq = 1u};
    hello.payload.hello = (tb_link_hello_t){TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, capabilities};
    (void)tb_link_receive(bench->core, &hello);
}

#endif
