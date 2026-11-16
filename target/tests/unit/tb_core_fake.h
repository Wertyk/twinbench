#ifndef TB_CORE_FAKE_H
#define TB_CORE_FAKE_H

#include "tb_core.h"
#include "tb_test.h"

#include <string.h>

typedef struct {
    tb_core_storage_t storage;
    tb_core_t *core;
    uint64_t now;
    tb_status_t send_status, event_status;
    tb_link_frame_t frames[128];
    tb_event_t events[128];
    size_t frame_count, event_count, now_calls;
} tb_fake_t;

static uint64_t fake_now(void *context) {
    tb_fake_t *fake = context;
    ++fake->now_calls;
    return fake->now;
}

static tb_status_t fake_event(void *context, const tb_event_t *event) {
    tb_fake_t *fake = context;
    TB_CHECK(fake->event_count < 128u);
    if (fake->event_count < 128u) fake->events[fake->event_count++] = *event;
    return fake->event_status;
}

static tb_status_t fake_send(void *context, const tb_link_frame_t *frame) {
    tb_fake_t *fake = context;
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    tb_link_error_t error = tb_link_encode(frame, bytes, sizeof(bytes), &written);
    TB_CHECK_EQ_U(error, TB_LINK_OK);
    TB_CHECK(fake->frame_count < 128u);
    if (error == TB_LINK_OK && fake->frame_count < 128u) {
        TB_CHECK_EQ_U(tb_link_decode(bytes, written, &fake->frames[fake->frame_count]), TB_LINK_OK);
        ++fake->frame_count;
    }
    return fake->send_status;
}

static inline void fake_init(tb_fake_t *fake) {
    memset(fake, 0, sizeof(*fake));
    fake->now = 1000;
    tb_ports_t ports = {fake, fake_now, fake_event, fake_send};
    TB_CHECK_EQ_U(tb_core_init(&fake->storage, &ports, &fake->core), TB_OK);
}

static inline tb_link_frame_t host_hello(uint32_t capabilities) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO, .seq = 90};
    frame.payload.hello = (tb_link_hello_t){TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, capabilities};
    return frame;
}

static inline void fake_connect(tb_fake_t *fake, uint32_t capabilities) {
    tb_link_frame_t hello = host_hello(capabilities);
    TB_CHECK_EQ_U(tb_link_receive(fake->core, &hello), TB_OK);
}

static inline uint32_t gpio_u8(tb_fake_t *fake, uint8_t kind, uint8_t pin, uint8_t value) {
    tb_gpio_command_t command = {.kind = kind, .pin = pin};
    command.argument.level = value;
    tb_gpio_result_t result = {UINT32_MAX};
    TB_CHECK_EQ_U(tb_gpio_execute(fake->core, &command, &result), TB_OK);
    return result.value;
}

static inline void expect_notice(const tb_link_frame_t *frame, uint8_t pin, uint8_t level,
                                 uint64_t t_ns, uint32_t related_seq) {
    TB_CHECK_EQ_U(frame->type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(frame->t_ns, t_ns);
    TB_CHECK_EQ_U(frame->payload.notice.kind, TB_NOTICE_INPUT_APPLIED);
    TB_CHECK_EQ_U(frame->payload.notice.pin, pin);
    TB_CHECK_EQ_U(frame->payload.notice.level, level);
    TB_CHECK_EQ_U(frame->payload.notice.related_seq, related_seq);
}

static inline void expect_gpio(const tb_link_frame_t *frame, uint8_t pin, uint8_t level,
                               uint8_t select, uint8_t pull, uint64_t t_ns) {
    TB_CHECK_EQ_U(frame->type, TB_LINK_GPIO_OUT);
    TB_CHECK_EQ_U(frame->t_ns, t_ns);
    TB_CHECK_EQ_U(frame->payload.gpio_out.pin, pin);
    TB_CHECK_EQ_U(frame->payload.gpio_out.level, level);
    TB_CHECK_EQ_U(frame->payload.gpio_out.select, select);
    TB_CHECK_EQ_U(frame->payload.gpio_out.pull, pull);
}

static inline void expect_pwm(const tb_link_frame_t *frame, uint8_t pin, uint16_t duty,
                              uint32_t frequency, uint8_t mode, uint64_t t_ns) {
    TB_CHECK_EQ_U(frame->type, TB_LINK_PWM);
    TB_CHECK_EQ_U(frame->t_ns, t_ns);
    TB_CHECK_EQ_U(frame->payload.pwm.pin, pin);
    TB_CHECK_EQ_U(frame->payload.pwm.range, TB_PWM_RANGE);
    TB_CHECK_EQ_U(frame->payload.pwm.duty, duty);
    TB_CHECK_EQ_U(frame->payload.pwm.frequency_hz, frequency);
    TB_CHECK_EQ_U(frame->payload.pwm.mode, mode);
}

static inline tb_link_frame_t host_input(uint8_t pin, uint8_t level, uint32_t seq, uint64_t t_ns) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_IN,
                             .seq = seq, .t_ns = t_ns};
    frame.payload.gpio_in = (tb_link_gpio_in_t){pin, level};
    return frame;
}

#endif /* TB_CORE_FAKE_H */
